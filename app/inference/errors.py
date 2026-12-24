"""定义模型调用对外公开的异常。"""

from app.errors.base import AppError
from app.inference.codes import InferenceCode


class InferenceError(AppError[InferenceCode], RuntimeError):
    """模型调用失败，不携带供应商响应正文。"""

    code_type = InferenceCode
