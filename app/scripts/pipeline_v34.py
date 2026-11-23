from pipeline_v33 import Pipeline as PreviousPipeline
from session_v34 import VERSION


class Pipeline(PreviousPipeline):
    version = VERSION
    supported_versions = PreviousPipeline.supported_versions | {'3.4.0', VERSION}
