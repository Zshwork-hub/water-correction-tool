"""QGIS plugin entry point. Import QGIS only when the plugin is activated."""


def classFactory(iface):
    from .provider import HydroPlugin
    return HydroPlugin()
