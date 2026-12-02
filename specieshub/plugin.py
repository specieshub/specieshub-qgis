"""Menu, toolbar, the hand-off to the background loader, and the layer the
load ends in (style, "Open in SpeciesHub" action, remembered request)."""

import os

from qgis.core import (Qgis, QgsApplication, QgsProject, QgsVectorLayer, QgsMarkerSymbol, QgsSingleSymbolRenderer,
                       QgsPalLayerSettings, QgsTextFormat, QgsVectorLayerSimpleLabeling, QgsAction, QgsProviderRegistry)
from qgis.PyQt.QtCore import QTimer
from qgis.PyQt.QtGui import QIcon
from qgis.PyQt.QtWidgets import QProgressBar, QPushButton
try:
    from qgis.PyQt.QtGui import QAction      # Qt 6
except ImportError:
    from qgis.PyQt.QtWidgets import QAction  # Qt 5

from . import auth
from .api import ApiClient, ApiError, AuthError
from .compat import enum_value
from .dialogs.about_dialog import AboutDialog
from .dialogs.add_layer_dialog import AddLayerDialog
from .dialogs.connect_dialog import ConnectDialog
from .loader import LoadTask
from .model import LayerRequest, REQUEST_PROPERTY, SERVER_PROPERTY, LOADED_PROPERTY, COLUMN_NAMES, field_name
from .settings import Settings

PLUGIN_DIR = os.path.dirname(__file__)
MENU = '&SpeciesHub'


class SpeciesHubPlugin:

    def __init__(self, iface):
        self.iface = iface
        self.settings = Settings()
        self.actions = []
        self.toolbar = None
        self._tasks = []  # keeps running tasks alive
        self._progress = {}  # task -> (message bar item, its timer)
        self._queue = []     # the layers a project's opening refreshes, one after another
        self.layer_action = None

    # -- QGIS plugin interface ----------------------------------------------

    def initGui(self):
        icon = QIcon(os.path.join(PLUGIN_DIR, 'resources', 'icon.svg'))
        self.toolbar = self.iface.addToolBar('SpeciesHub')
        self.toolbar.setObjectName('SpeciesHubToolbar')
        # The logo sits on the toolbar button and on the submenu; the menu item
        # is text. macOS shows a menu action's icon whatever
        # setIconVisibleInMenu says, so the toolbar gets an action of its own.
        self._add_action(None, 'Add data...', self.add_layer)
        self.toolbar_action = QAction(icon, 'Add data...', self.iface.mainWindow())
        self.toolbar_action.triggered.connect(self.add_layer)
        self.toolbar.addAction(self.toolbar_action)
        self._add_action(None, 'Refresh layer', lambda: self.refresh_layer())
        # Refresh where GIS people look for it: the layer's own right-click
        # menu, on SpeciesHub layers only - no toolbar button (0.1.4)
        self.layer_action = QAction('Refresh from SpeciesHub', self.iface.mainWindow())
        self.layer_action.triggered.connect(lambda: self.refresh_layer())
        self.iface.addCustomActionForLayerType(self.layer_action, '', enum_value(Qgis, 'LayerType', 'Vector'), False)
        QgsProject.instance().layersAdded.connect(self._offer_layer_action)
        self._offer_layer_action(QgsProject.instance().mapLayers().values())
        QgsProject.instance().readProject.connect(self._project_opened)
        self.open_action = self._add_action(None, 'Refresh layers when a project opens', self._toggle_refresh_on_open)
        self.open_action.setCheckable(True)
        self.open_action.setChecked(self.settings.refresh_on_open)
        # One item for the connection: "Sign in..." until there is one, then
        # who is signed in (the dialog behind it holds Disconnect)
        self.account_action = self._add_action(None, 'Sign in...', self.connect)
        self._add_action(None, 'About SpeciesHub', self.about)
        menu = self._plugin_menu()
        if menu is not None:
            menu.setIcon(icon)
            menu.aboutToShow.connect(self._refresh_account_action)
        self._refresh_account_action()

    def unload(self):
        for action in self.actions:
            self.iface.removePluginMenu(MENU, action)
            if self.toolbar is not None:
                self.toolbar.removeAction(action)
        self.actions = []
        if self.toolbar is not None:
            self.toolbar.deleteLater()
            self.toolbar = None
        self.toolbar_action = None
        for task in list(self._progress):
            self._hide_progress(task)
        self._queue = []
        for signal, slot in ((QgsProject.instance().layersAdded, self._offer_layer_action),
                             (QgsProject.instance().readProject, self._project_opened)):
            try:
                signal.disconnect(slot)
            except TypeError:
                pass
        if self.layer_action is not None:
            self.iface.removeCustomActionForLayerType(self.layer_action)
            self.layer_action = None

    # QGIS builds the submenu named MENU inside the Plugins menu on the first
    # addPluginToMenu; found by title (QGIS may keep or drop the '&') so the
    # logo can go on it
    def _plugin_menu(self):
        plugins_menu = self.iface.pluginMenu() if hasattr(self.iface, 'pluginMenu') else None
        if plugins_menu is None:
            return None
        wanted = MENU.replace('&', '')
        for action in plugins_menu.actions():
            if action.menu() is not None and action.menu().title().replace('&', '') == wanted:
                return action.menu()
        return None

    def _refresh_account_action(self):
        if self.settings.is_connected() and auth.token_exists(self.settings.authcfg):
            who = self.settings.user_name or self.settings.user_email or self.settings.server_url
            self.account_action.setText('Signed in as %s' % who)
        else:
            self.account_action.setText('Sign in...')

    def _add_action(self, icon, text, slot, toolbar=False):
        action = QAction(icon, text, self.iface.mainWindow()) if icon is not None else QAction(text, self.iface.mainWindow())
        action.triggered.connect(slot)
        self.iface.addPluginToMenu(MENU, action)
        if toolbar and self.toolbar is not None:
            self.toolbar.addAction(action)
        self.actions.append(action)
        return action

    # -- commands -----------------------------------------------------------

    def connect(self):
        ConnectDialog(self.settings, self.iface.mainWindow()).exec()
        self._refresh_account_action()

    def about(self):
        AboutDialog(self.settings, self.iface.mainWindow()).exec()
        self._refresh_account_action()  # the card can sign in or out

    def add_layer(self):
        if self._busy() or not self._ensure_connected():
            return
        dialog = AddLayerDialog(self._client(), self.settings, self.iface, self.iface.mainWindow())
        try:
            dialog.load_reference_lists()
        except AuthError as e:
            self._message(str(e), 'warning')
            self.connect()
            return
        except ApiError as e:
            self._message(str(e), 'critical')
            return
        if not dialog.exec():
            return
        self._start(dialog.request, dialog.path, dialog.layer_name,
                    expected_total=dialog.total if dialog.total_exact else None)

    # Only what changed since the layer's last read (loadedAt); the whole layer
    # again when it has none or the server cannot list the changes
    def refresh_layer(self, layer=None, quiet=False):
        layer = layer or self.iface.activeLayer()
        stored = layer.customProperty(REQUEST_PROPERTY) if layer is not None else None
        if not stored:
            if not quiet:
                self._message('Select a SpeciesHub layer first.', 'info')
            return
        if quiet:
            if self._tasks:
                return
        elif self._busy():
            return
        parts = QgsProviderRegistry.instance().decodeUri('ogr', layer.source())
        path, layer_name = parts.get('path') or '', parts.get('layerName') or layer.name()
        if not path:
            if not quiet:
                self._message('The layer file could not be found.', 'warning')
            return
        if quiet:
            # never a window on its own - no sign-in, and no QGIS master password
            # prompt before the person has unlocked it this session: a project
            # opened offline, signed out or locked stays as saved
            if not (self.settings.is_connected() and auth.unlocked() and auth.token_exists(self.settings.authcfg)):
                return
        elif not self._ensure_connected():
            return
        since = str(layer.customProperty(LOADED_PROPERTY) or '') or None
        self._start(LayerRequest.from_json(str(stored)), path, layer_name, existing=layer, since=since, quiet=quiet)

    def _is_ours(self, layer):
        return isinstance(layer, QgsVectorLayer) and bool(layer.customProperty(REQUEST_PROPERTY))

    def _offer_layer_action(self, layers):
        for layer in layers:
            if self.layer_action is not None and self._is_ours(layer):
                self.iface.addCustomActionForLayer(self.layer_action, layer)

    def _toggle_refresh_on_open(self, checked):
        self.settings.refresh_on_open = bool(checked)

    # A project opened: its SpeciesHub layers catch up one after another, from
    # this account's server only, quietly unless something changed
    def _project_opened(self, *_):
        if not self.settings.refresh_on_open:
            return
        server = (self.settings.server_url or '').rstrip('/')
        self._queue = [layer.id() for layer in QgsProject.instance().mapLayers().values()
                       if self._is_ours(layer) and str(layer.customProperty(SERVER_PROPERTY) or '').rstrip('/') == server]
        QTimer.singleShot(1500, self._next_queued)

    def _next_queued(self):
        while self._queue and not self._tasks:
            layer = QgsProject.instance().mapLayer(self._queue.pop(0))
            if layer is not None:
                self.refresh_layer(layer, quiet=True)
                return

    # -- loading ------------------------------------------------------------

    def _start(self, request, path, layer_name, existing=None, expected_total=None, since=None, quiet=False):
        task = LoadTask(self.settings.server_url, self.settings.authcfg, self.settings.locale, request, path, layer_name,
                        on_done=lambda t, ok: self._done(t, ok, existing), vernacular=self.settings.vernacular,
                        expected_total=expected_total, since=since, quiet=quiet)
        self._tasks.append(task)
        QgsApplication.taskManager().addTask(task)
        self._show_progress(task)

    # One load at a time (0.1.4): a second one would only share the line and the server
    def _busy(self):
        if not self._tasks:
            return False
        self._message('A SpeciesHub load is already running. Wait for it to finish, or cancel it above the map.',
                      'warning')
        return True

    # The load's progress above the map, where people look (the task manager's
    # bar in the status bar went unseen): sites read of the total when there is
    # one, a moving bar and the count so far when there is not, and Cancel
    def _show_progress(self, task):
        bar = self.iface.messageBar()
        item = bar.createMessage('SpeciesHub', 'Loading %s...' % task.layer_name)
        progress = QProgressBar()
        progress.setMaximumWidth(240)
        progress.setRange(0, 0)
        cancel = QPushButton('Cancel')
        cancel.clicked.connect(lambda: task.cancel())
        item.layout().addWidget(progress)
        item.layout().addWidget(cancel)
        shown = bar.pushWidget(item, enum_value(Qgis, 'MessageLevel', 'Info'), 0)
        timer = QTimer()
        timer.setInterval(500)
        timer.timeout.connect(lambda: self._update_progress(task, shown, progress))
        timer.start()
        self._progress[task] = (shown, timer)

    def _update_progress(self, task, item, progress):
        try:
            if task.adding_columns:
                progress.setRange(0, 0)
                item.setText('%s: adding the recorded field columns...' % task.layer_name)
            elif task.total:
                progress.setRange(0, 100)
                progress.setValue(min(99, int(100 * task.sites / task.total)))
                item.setText('%s %s: %s of %s sites' % ('Refreshing' if task.since else 'Loading', task.layer_name,
                                                        format(task.sites, ','), format(int(task.total), ',')))
            elif task.since and not task.sites:
                progress.setRange(0, 0)
                item.setText('Refreshing %s: looking for changes...' % task.layer_name)
            else:
                progress.setRange(0, 0)
                item.setText('%s %s: %s sites so far' % ('Refreshing' if task.since else 'Loading', task.layer_name,
                                                         format(task.sites, ',')))
        except RuntimeError:  # the person closed the message: the load goes on without it
            self._hide_progress(task)

    def _hide_progress(self, task):
        shown, timer = self._progress.pop(task, (None, None))
        if timer is not None:
            timer.stop()
        if shown is not None:
            try:
                self.iface.messageBar().popWidget(shown)
            except RuntimeError:
                pass

    def _done(self, task, ok, existing):
        if task in self._tasks:
            self._tasks.remove(task)
        self._hide_progress(task)
        QTimer.singleShot(0, self._next_queued)
        if not ok:
            if task.isCanceled():
                self._message('Loading cancelled.', 'warning')
            elif task.quiet:
                self._message('%s could not be refreshed: %s' % (task.layer_name, task.error or 'unknown error'), 'warning')
            else:
                self._message(task.error or 'Loading failed.', 'critical')
            return
        if existing is not None:
            try:
                existing.reload()  # new field columns as well as the rows
                alias_recorded_fields(existing, task.request)
                if task.server_time:
                    existing.setCustomProperty(LOADED_PROPERTY, task.server_time)
                existing.triggerRepaint()
            except RuntimeError:
                return  # the layer was removed while it refreshed
            if not task.incremental:
                self._message('%s refreshed: %s observations.' % (existing.name(), format(task.count, ',')), 'success')
            elif task.sites or task.removed_sites:
                changes = []
                if task.sites:
                    changes.append('%s site%s new or changed' % (format(task.sites, ','), '' if task.sites == 1 else 's'))
                if task.removed_sites:
                    changes.append('%s removed' % format(task.removed_sites, ','))
                self._message('%s: %s.' % (existing.name(), ', '.join(changes)), 'success')
            elif not task.quiet:
                self._message('%s is up to date.' % existing.name(), 'success')
            return
        layer = QgsVectorLayer('%s|layername=%s' % (task.path, task.layer_name), task.layer_name, 'ogr')
        if not layer.isValid():
            self._message('The loaded layer could not be opened.', 'critical')
            return
        style_layer(layer)
        alias_recorded_fields(layer, task.request)
        layer.setCustomProperty(REQUEST_PROPERTY, task.request.to_json())
        layer.setCustomProperty(SERVER_PROPERTY, task.server_url)
        if task.server_time:
            layer.setCustomProperty(LOADED_PROPERTY, task.server_time)
        QgsProject.instance().addMapLayer(layer)  # layersAdded gives it the right-click Refresh
        self._message('%s observations loaded.' % format(task.count, ','), 'success')

    # -- helpers ------------------------------------------------------------

    def _client(self):
        return ApiClient(self.settings.server_url, self.settings.authcfg, self.settings.locale,
                         vernacular=self.settings.vernacular)

    def _ensure_connected(self):
        if self.settings.is_connected() and auth.token_exists(self.settings.authcfg):
            if not self.settings.has_profile():
                # a sign-in from before the plugin kept the account's language: read it once
                try:
                    self.settings.remember_profile(self._client().profile())
                except ApiError:
                    pass
            return True
        self.settings.clear_connection()
        self.connect()
        return self.settings.is_connected()

    def _message(self, text, level):
        bar = self.iface.messageBar()
        levels = {'info': 'Info', 'success': 'Success', 'warning': 'Warning', 'critical': 'Critical'}
        bar.pushMessage('SpeciesHub', text, enum_value(Qgis, 'MessageLevel', levels[level]), 8)


def alias_recorded_fields(layer, request):
    """The recorded fields' columns show the form's label in the attribute
    table; the column itself keeps the field's name for expressions."""
    labels = {str(name): str(label) for name, label in request.field_labels if label}
    for index, field in enumerate(layer.fields()):
        column = field.name()
        if column in COLUMN_NAMES or column == 'fid':
            continue
        label = labels.get(field_name(column))
        if label and label != column:
            layer.setFieldAlias(index, label)


def style_layer(layer):
    """Green points with a white rim, species labels when zoomed in, and the
    "Open in SpeciesHub" action on the url field."""
    symbol = QgsMarkerSymbol.createSimple({'name': 'circle', 'color': '#2e7d32', 'outline_color': '#ffffff',
                                           'outline_width': '0.4', 'size': '2.6'})
    layer.setRenderer(QgsSingleSymbolRenderer(symbol))

    labels = QgsPalLayerSettings()
    labels.fieldName = 'species'
    labels.enabled = True
    text = QgsTextFormat()
    text.setSize(9)
    labels.setFormat(text)
    labels.scaleVisibility = True
    labels.minimumScale = 50000
    labels.maximumScale = 0
    labels.placement = Qgis.LabelPlacement.AroundPoint
    layer.setLabeling(QgsVectorLayerSimpleLabeling(labels))
    layer.setLabelsEnabled(True)

    action = QgsAction(enum_value(QgsAction, 'ActionType', 'OpenUrl'), 'Open in SpeciesHub', '[% "url" %]', False)
    layer.actions().addAction(action)
