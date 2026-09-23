from pydantic import BaseModel

class Token(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int

class RefreshRequest(BaseModel):
    refresh_token: str

class TokenRefresh(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int