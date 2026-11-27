from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator


class ProductOut(BaseModel):
    id: int
    name: str
    description: str
    price_rub: int
    quantity: int
    available: int
    image_url: str | None
    is_active: bool
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class ProductCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=4000)
    price_rub: int = Field(gt=0, le=100_000_000)
    quantity: int = Field(ge=0, le=1_000_000)
    is_active: bool = True

    @field_validator("name")
    @classmethod
    def name_not_blank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Название не может быть пустым")
        return value


class ProductPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=4000)
    price_rub: int | None = Field(default=None, gt=0, le=100_000_000)
    quantity: int | None = Field(default=None, ge=0, le=1_000_000)
    is_active: bool | None = None

    @field_validator("name")
    @classmethod
    def patch_name_not_blank(cls, value: str | None) -> str | None:
        if value is None:
            raise ValueError("Название не может быть пустым")
        value = value.strip()
        if not value:
            raise ValueError("Название не может быть пустым")
        return value

    @field_validator("description", "price_rub", "quantity", "is_active")
    @classmethod
    def patch_values_not_null(cls, value):
        if value is None:
            raise ValueError("Передайте значение или исключите поле")
        return value


class OrderCreate(BaseModel):
    product_id: int = Field(gt=0)
    idempotency_key: str = Field(min_length=16, max_length=64, pattern=r"^[a-zA-Z0-9-]+$")


class OrderStatusUpdate(BaseModel):
    status: str = Field(pattern=r"^(new|awaiting_payment|payment_confirmed|completed|cancelled)$")
    payment_verified: bool = False


class IdentityOut(BaseModel):
    user_id: int
    username: str | None
    full_name: str
    is_admin: bool


class OrderOut(BaseModel):
    id: int
    user_id: int
    username: str | None
    customer_name: str
    product_id: int | None
    product_name: str
    price_rub: int
    status: str
    payment_verified: bool
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)
