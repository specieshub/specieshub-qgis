"""Background load: the pages of one LayerRequest into a GeoPackage layer.
Runs as a QgsTask so QGIS stays responsive; its progress shows above the map
(plugin.py), cancel is honoured between pages and inside a request (QgsFeedback).

The recorded fields' columns come from the data, as the app's download
spreads them: the pages are written with the table's own columns while the
observations' field values are kept aside, and once the last page is in, one
column per field that has a value somewhere is added to the file and filled.
A field nobody filled gets no column (Danas, 2026-10-28, after prod showed a
table of NULL columns from the type definitions).

A refresh with `since` (0.1.4, server 1.1.67) changes the layer in place: the
server lists the sites changed or removed since the last read, their
observations are deleted from the layer and the sites that still match come
back as new rows; a field column they need is added on the way. When the
server cannot answer that (older, or more changes than its lists hold) the
layer is reloaded whole. A cancelled refresh leaves `loadedAt` as it was, so
the next one repeats the same changes.
"""

import os

from qgis.core import (QgsTask, QgsFeedback, QgsVectorFileWriter, QgsCoordinateReferenceSystem, QgsFeature,
                       QgsCoordinateTransformContext, QgsWkbTypes, QgsVectorLayer, QgsFeatureRequest)

from . import model
from .api import ApiClient, ApiError
from .compat import enum_value



class LoadTask(QgsTask):

    def __init__(self, server_url, authcfg, locale, request, path, layer_name, on_done=None, vernacular='',
                 expected_total=None, since=None, quiet=False):
        super().__init__('SpeciesHub: loading observations', enum_value(QgsTask, 'Flag', 'CanCancel'))
        self.server_url = server_url
        self.authcfg = authcfg
        self.locale = locale
        self.vernacular = vernacular
        self.request = request
        self.path = path
        self.layer_name = layer_name
        self.on_done = on_done
        self.feedback = QgsFeedback()
        self.fields = model.build_fields()
        self.count = 0          # observations written
        self.sites = 0          # sites read, against the server's total for the progress
        # The sites to read: the dialog's exact count when it had one, else the
        # first page's total unless that stopped at the query's cap (then the
        # progress counts sites without a percentage)
        self.total = int(expected_total) if expected_total else None
        self.total_capped = False
        self.adding_columns = False  # the last step, after every page is in
        self.since = since       # a refresh: the layer's loadedAt
        self.quiet = quiet       # the refresh when a project opens: a note only when something changed
        self.incremental = False # True once the refresh is applied in place
        self.removed_sites = 0   # a refresh's sites that left the layer
        self.server_time = None  # the layer's next loadedAt
        self.recorded = {}      # observation id -> {field: text}, the observations with a value
        self.columns = []       # the recorded fields' columns, in the order they are added
        self.error = ''

    def cancel(self):
        self.feedback.cancel()
        super().cancel()

    def run(self):
        try:
            if self.since and self._refresh_in_place():
                self.setProgress(100.0)
                return True
            if self.isCanceled():
                return False
            self.since = None  # reloaded whole
            if not self._write_pages():
                return False
            self._add_recorded_columns()
            self.setProgress(100.0)
            return True
        except ApiError as e:
            self.error = str(e)
            return False
        except Exception as e:  # anything else is still reported, not lost in the task
            self.error = '%s: %s' % (type(e).__name__, e)
            return False

    def _write_pages(self):
        client = ApiClient(self.server_url, self.authcfg, self.locale, feedback=self.feedback,
                           vernacular=self.vernacular)
        writer = self._open_writer()
        try:
            after = None
            while True:
                if self.isCanceled():
                    return False
                page = client.query(model.ENDPOINT, self.request.body(after))
                if after is None:
                    self.server_time = page.get('serverTime')
                if self.total is None and after is None:
                    self.total_capped = bool(page.get('totalCapped'))
                    self.total = None if self.total_capped else page.get('total')
                rows = page.get('rows') or []
                features = []
                for row in rows:
                    for feature, recorded in model.features_from_row(row, self.fields, self.server_url):
                        features.append(feature)
                        if recorded:
                            self.recorded[feature['observation_id']] = recorded
                if not writer.addFeatures(features):
                    raise ApiError('Could not write to ' + self.path + ': ' + writer.errorMessage())
                self.count += len(features)
                self.sites += len(rows)
                if self.total:
                    self.setProgress(min(95.0, 95.0 * self.sites / self.total))
                after = page.get('nextCursor')
                if not page.get('hasMore') or not after:
                    return True
        finally:
            del writer  # closes the file

    # The refresh: True when applied in place, False when the layer has to be
    # reloaded whole (or the refresh was cancelled - run() checks)
    def _refresh_in_place(self):
        client = ApiClient(self.server_url, self.authcfg, self.locale, feedback=self.feedback,
                           vernacular=self.vernacular)
        page = client.query(model.ENDPOINT, self.request.body(since=self.since))
        if 'changed' not in page or page.get('capped'):
            return False  # a server before 1.1.67, or more changes than its lists hold
        layer = QgsVectorLayer('%s|layername=%s' % (self.path, self.layer_name), self.layer_name, 'ogr')
        if not layer.isValid():
            return False
        self.incremental = True
        self.server_time = page.get('serverTime')
        self.total = None if page.get('totalCapped') else page.get('total')
        provider = layer.dataProvider()
        dropped = self._drop_sites(layer, set(page.get('changed') or []) | set(page.get('removed') or []))
        returned = set()
        while True:
            rows = page.get('rows') or []
            returned.update(str(row.get('id') or '') for row in rows)
            self._add_rows(layer, provider, rows)
            self.sites += len(rows)
            if self.total:
                self.setProgress(min(99.0, 99.0 * self.sites / self.total))
            after = page.get('nextCursor')
            if not page.get('hasMore') or not after or self.isCanceled():
                break
            page = client.query(model.ENDPOINT, self.request.body(after, since=self.since))
        self.removed_sites = len(dropped - returned)
        return not self.isCanceled()

    # Deletes the observations of these sites from the layer; the site ids it held
    def _drop_sites(self, layer, site_ids):
        if not site_ids:
            return set()
        site_index = layer.fields().indexOf('site_id')
        request = QgsFeatureRequest().setFlags(enum_value(QgsFeatureRequest, 'Flag', 'NoGeometry')).setSubsetOfAttributes([site_index])
        fids, found = [], set()
        for feature in layer.getFeatures(request):
            site_id = feature[site_index]
            if site_id in site_ids:
                fids.append(feature.id())
                found.add(site_id)
        if fids and not layer.dataProvider().deleteFeatures(fids):
            raise ApiError('Could not update ' + self.path)
        return found

    # One page of a refresh as the layer's own features: its columns, with the
    # recorded field values in theirs (a column added when a field first has one)
    def _add_rows(self, layer, provider, rows):
        pairs = [pair for row in rows for pair in model.features_from_row(row, self.fields, self.server_url)]
        if not pairs:
            return
        missing = sorted({model.column_name(name) for _feature, recorded in pairs for name in recorded}
                         - set(layer.fields().names()))
        if missing:
            if not provider.addAttributes([model.recorded_field(column) for column in missing]):
                raise ApiError('Could not add the recorded fields to ' + self.path)
            layer.updateFields()
            self.columns.extend(missing)
        fields = layer.fields()
        base = [f.name() for f in self.fields]
        features = []
        for source, recorded in pairs:
            feature = QgsFeature(fields)
            feature.setGeometry(source.geometry())
            for name in base:
                feature[name] = source[name]
            for name, value in recorded.items():
                feature[model.column_name(name)] = value
            features.append(feature)
        if not provider.addFeatures(features):
            raise ApiError('Could not write to ' + self.path)
        self.count += len(features)

    # The fields with a value, as columns: the forms' order first (field_labels),
    # then the rest - fields no type defines any more - by name
    def _used_fields(self):
        used = set()
        for recorded in self.recorded.values():
            used.update(recorded)
        ordered = [name for name, _label in self.request.field_labels if name in used]
        return ordered + sorted(used - set(ordered))

    def _add_recorded_columns(self):
        self.adding_columns = True
        fields = self._used_fields()
        if not fields:
            return
        layer = QgsVectorLayer('%s|layername=%s' % (self.path, self.layer_name), self.layer_name, 'ogr')
        if not layer.isValid():
            raise ApiError('Could not reopen ' + self.path + ' to add the recorded fields.')
        provider = layer.dataProvider()
        self.columns = [model.column_name(name) for name in fields]
        if not provider.addAttributes([model.recorded_field(column) for column in self.columns]):
            raise ApiError('Could not add the recorded fields to ' + self.path)
        layer.updateFields()
        index = {name: layer.fields().indexOf(column) for name, column in zip(fields, self.columns)}
        id_index = layer.fields().indexOf('observation_id')
        request = QgsFeatureRequest().setFlags(enum_value(QgsFeatureRequest, 'Flag', 'NoGeometry')).setSubsetOfAttributes([id_index])
        changes = {}
        for feature in layer.getFeatures(request):
            recorded = self.recorded.get(feature[id_index])
            if recorded:
                changes[feature.id()] = {index[name]: value for name, value in recorded.items()}
            if len(changes) >= 5000:
                self._apply(provider, changes)
                changes = {}
            if self.isCanceled():
                return
        if changes:
            self._apply(provider, changes)
        self.setProgress(99.0)

    def _apply(self, provider, changes):
        if not provider.changeAttributeValues(changes):
            raise ApiError('Could not fill the recorded fields in ' + self.path)

    def _open_writer(self):
        options = QgsVectorFileWriter.SaveVectorOptions()
        options.driverName = 'GPKG'
        options.layerName = self.layer_name
        options.fileEncoding = 'UTF-8'
        existing = os.path.exists(self.path)
        options.actionOnExistingFile = enum_value(
            QgsVectorFileWriter, 'ActionOnExistingFile',
            'CreateOrOverwriteLayer' if existing else 'CreateOrOverwriteFile')
        writer = QgsVectorFileWriter.create(
            self.path, self.fields, enum_value(QgsWkbTypes, 'Type', 'Point'),
            QgsCoordinateReferenceSystem('EPSG:4326'), QgsCoordinateTransformContext(), options)
        if writer.hasError() != enum_value(QgsVectorFileWriter, 'WriterError', 'NoError'):
            raise ApiError('Could not create ' + self.path + ': ' + writer.errorMessage())
        return writer

    def finished(self, result):
        if self.on_done is not None:
            self.on_done(self, result)
