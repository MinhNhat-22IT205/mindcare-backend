"""Public error codes only: never persist a provider response or private context."""


class ReportAnalysisError(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)
