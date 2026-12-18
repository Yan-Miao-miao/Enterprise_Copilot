from pydantic import BaseModel

class Token(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int

class RefreshRequest(BaseModel):
    refresh_token: str

class TokenRefresh(BaseModel):
    """刷新响应。

    ⚠️ Sprint 5 Step 5.3b 起**必须**返回新的 refresh_token —— 这是 rotation 的
       前提：旧的在这次刷新时就被作废了，不回传新的，客户端第一次刷新后
       就再也没有可用凭证。

       （Sprint 5 之前这里没有 refresh_token，且有测试锁住"不回传"，
         那条行为是有意的取舍，现在前提变了所以要**故意改掉**它。）
    """

    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int