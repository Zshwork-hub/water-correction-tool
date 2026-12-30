"""Register a Processing provider in both desktop and qgis_process sessions."""

from qgis.core import QgsApplication, QgsProcessingProvider

from .algorithm import CheckNetwork
from .domain_algorithm import CheckDomain


class HydroProvider(QgsProcessingProvider):
    def id(self):
        return "hydrod8"

    def name(self):
        return "水文网络检查 · Hydro D8"

    def supportedOutputVectorLayerExtensions(self):
        return ["gpkg"]

    def supportedOutputTableExtensions(self):
        return ["gpkg"]

    def defaultVectorFileExtension(self, hasGeometry=True):
        return "gpkg"

    def loadAlgorithms(self):
        self.addAlgorithm(CheckNetwork())
        self.addAlgorithm(CheckDomain())


class HydroPlugin:
    def __init__(self):
        self.provider = None

    def initGui(self):
        self.initProcessing()

    def initProcessing(self):
        if self.provider is not None:
            return
        provider = HydroProvider()
        if not QgsApplication.processingRegistry().addProvider(provider):
            raise RuntimeError("无法注册 Hydro D8，请检查是否重复安装。")
        self.provider = provider

    def unload(self):
        if self.provider is not None:
            QgsApplication.processingRegistry().removeProvider(self.provider)
            self.provider = None
