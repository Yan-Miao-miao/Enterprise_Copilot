class AppError(Exception):
    def __init__(self, message: str = "处理失败", code: str = "APP_ERROR"):
        self.message = message
        self.code = code 
        super().__init__(self.message)


class UserAlreadyExistsError(AppError):
    def __init__(self, message: str = "用户名或邮箱已被占用"):
        super().__init__(message, code="USER_ALREADY_EXISTS")

class InvalidCredentialsError(AppError):
    def __init__(self, message = "用户名或密码错误"):
        super().__init__(message, code="INVALID_CREDENTIALS")
