def classFactory(iface):
    from .plugin import GeoPDFPlugin
    return GeoPDFPlugin(iface)
