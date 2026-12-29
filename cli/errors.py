class CliError(Exception):
    def __init__(self, code, message, exit_code=1, hint=None, details=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.exit_code = exit_code
        self.hint = hint
        self.details = details

    def to_dict(self):
        error = {"code": self.code, "message": self.message}
        if self.hint:
            error["hint"] = self.hint
        if self.details is not None:
            error["details"] = self.details
        return {"ok": False, "error": error}


class CommandExit(Exception):
    """携带自定义 payload 和非零退出码（用于 doctor 等需要在结果中报告失败的命令）。"""

    def __init__(self, payload, exit_code):
        super().__init__("command failed")
        self.payload = payload
        self.exit_code = exit_code


# 退出码约定
EXIT_OK = 0
EXIT_GENERAL = 1
EXIT_USAGE = 2
EXIT_AUTH = 3
EXIT_NOT_FOUND = 4
EXIT_NETWORK = 5
EXIT_DOWNLOAD = 6
