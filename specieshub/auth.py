"""The token lives in the QGIS authentication database, encrypted under the
master password (the system keychain on macOS and Windows), as an "API header"
configuration whose one header is Authorization. Requests reference it by id;
the plugin never reads the token back.
"""

from qgis.core import QgsApplication, QgsAuthMethodConfig

METHOD = 'APIHeader'  # QGIS 3.30+


class AuthError(Exception):
    pass


def _manager():
    manager = QgsApplication.authManager()
    if manager is None:
        raise AuthError('The QGIS authentication system is not available.')
    return manager


def method_available():
    try:
        return METHOD in _manager().authMethodsKeys()
    except AuthError:
        return False


def store_token(token, label):
    """Save a bearer token; returns the authentication config id."""
    if not method_available():
        raise AuthError('This QGIS build has no "API header" authentication method (QGIS 3.30 or later is needed).')
    manager = _manager()
    if manager.isDisabled():
        raise AuthError('The QGIS authentication system is switched off in this session. Restart QGIS and sign in again.')
    config = QgsAuthMethodConfig(METHOD)
    config.setName(label)
    config.setConfig('Authorization', 'Bearer ' + token.strip())
    # QGIS 4.4 answers (ok, stored config) and leaves the id on the copy; earlier
    # versions answer ok and set the id on the config passed in (0.1.5)
    answer = manager.storeAuthenticationConfig(config)
    stored, ok = (answer[1], answer[0]) if isinstance(answer, tuple) else (config, answer)
    if not ok or not stored.id():
        raise AuthError('QGIS could not store the token in its authentication database.')
    return stored.id()


def remove_token(authcfg):
    if authcfg:
        try:
            _manager().removeAuthenticationConfig(authcfg)
        except AuthError:
            pass


def token_exists(authcfg):
    try:
        return bool(authcfg) and authcfg in _manager().configIds()
    except AuthError:
        return False


def unlocked():
    """True when this session already has the master password, so reading the
    token asks nothing: the refresh when a project opens waits for it (0.1.4)."""
    try:
        return _manager().masterPasswordIsSet()
    except AuthError:
        return False
