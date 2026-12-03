from pydantic import BaseModel, ConfigDict, EmailStr, Field
from typing import Literal, Optional
from datetime import datetime


class UserCreate(BaseModel):
    email: EmailStr
    password: str = Field(..., min_length=8, max_length=128)


class UserLogin(BaseModel):
    email: EmailStr
    password: str = Field(..., min_length=1, max_length=128)


class UserResponse(BaseModel):
    id: str
    email: str
    role: str
    is_verified: bool
    tokens: int
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"


class RefreshRequest(BaseModel):
    refresh_token: str = Field(..., min_length=1, max_length=512)


class VerifyEmailRequest(BaseModel):
    token: str = Field(..., min_length=1, max_length=512)


class ResetPasswordRequestRequest(BaseModel):
    email: EmailStr


class ResetPasswordConfirmRequest(BaseModel):
    token: str = Field(..., min_length=1, max_length=512)
    new_password: str = Field(..., min_length=8, max_length=128)


class FirebaseLoginRequest(BaseModel):
    token: str = Field(..., min_length=1, max_length=4096)


class SendOTPRequest(BaseModel):
    email: EmailStr
    purpose: Literal["login", "register", "reset_password", "verify_email"] = "login"


class VerifyOTPRequest(BaseModel):
    email: EmailStr
    code: str = Field(..., min_length=4, max_length=12)
    purpose: Literal["login", "register", "reset_password", "verify_email"] = "login"
