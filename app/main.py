import logging
import uuid
from datetime import datetime, timezone
from pathlib import Path

from fastapi import Depends, FastAPI, File, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.auth import TelegramUser, admin_from_init_data, get_telegram_user
from app.config import get_settings
from app.database import Base, engine, ensure_runtime_columns, get_db
from app.models import CartItem, Order, Product, TradeChat
from app.notifications import notify_new_order, notify_order_status
from app.schemas import IdentityOut, OrderCreate, OrderOut, OrderStatusUpdate, ProductCreate, ProductOut, ProductPatch

settings = get_settings()
logging.basicConfig(level=settings.log_level.upper())
logger = logging.getLogger(__name__)
Base.metadata.create_all(bind=engine)
ensure_runtime_columns()
Path(settings.upload_dir).mkdir(parents=True, exist_ok=True)
WEB_DIR = Path(__file__).resolve().parent.parent / "web"

app = FastAPI(title="WAREX SHOP API", version="1.0.0", docs_url=None, redoc_url=None)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.allowed_origins,
    allow_credentials=False,
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "X-Telegram-Init-Data", "Idempotency-Key"],
)
app.mount("/uploads", StaticFiles(directory=settings.upload_dir), name="uploads")


def available_stock(db: Session, product: Product) -> int:
    reserved = db.scalar(
        select(func.count(Order.id)).where(Order.product_id == product.id, Order.status.in_(["new", "awaiting_payment"]))
    ) or 0
    return max(0, product.quantity - reserved)


def product_out(product: Product, db: Session) -> ProductOut:
    image_url = f"/uploads/{product.image_path}" if product.image_path else None
    return ProductOut(
        id=product.id,
        name=product.name,
        description=product.description,
        price_rub=product.price_rub,
        quantity=product.quantity,
        available=available_stock(db, product),
        image_url=image_url,
        is_active=product.is_active,
        created_at=product.created_at,
    )


@app.get("/health")
def health(db: Session = Depends(get_db)):
    db.execute(select(1))
    return {"ok": True}


@app.get("/api/auth/me", response_model=IdentityOut)
def identity(user: TelegramUser = Depends(get_telegram_user)):
    return IdentityOut(user_id=user.user_id, username=user.username, full_name=user.full_name, is_admin=user.user_id == settings.admin_id)


@app.get("/api/products", response_model=list[ProductOut])
def list_products(db: Session = Depends(get_db)):
    products = db.scalars(select(Product).where(Product.is_active.is_(True)).order_by(Product.created_at.desc())).all()
    return [product_out(item, db) for item in products]


@app.get("/api/orders/mine", response_model=list[OrderOut])
def my_orders(user: TelegramUser = Depends(get_telegram_user), db: Session = Depends(get_db)):
    return db.scalars(select(Order).where(Order.user_id == user.user_id).order_by(Order.created_at.desc()).limit(100)).all()


@app.get("/api/orders/{order_id}", response_model=OrderOut)
def get_my_order(order_id: int, user: TelegramUser = Depends(get_telegram_user), db: Session = Depends(get_db)):
    order = db.scalar(select(Order).where(Order.id == order_id, Order.user_id == user.user_id))
    if not order:
        raise HTTPException(status_code=404, detail="Заказ не найден")
    return order


@app.post("/api/orders", response_model=OrderOut, status_code=201)
async def create_order(payload: OrderCreate, user: TelegramUser = Depends(get_telegram_user), db: Session = Depends(get_db)):
    existing = db.scalar(select(Order).where(Order.user_id == user.user_id, Order.idempotency_key == payload.idempotency_key))
    if existing:
        return existing
    product = db.scalar(select(Product).where(Product.id == payload.product_id, Product.is_active.is_(True)))
    if not product:
        raise HTTPException(status_code=404, detail="Подарок больше не доступен")
    # Conditional write serializes competing reservations on SQLite and PostgreSQL.
    reserved = select(func.count(Order.id)).where(Order.product_id == product.id, Order.status.in_(["new", "awaiting_payment"])).scalar_subquery()
    reservation_guard = db.execute(
        update(Product)
        .where(Product.id == product.id, Product.is_active.is_(True), Product.quantity > reserved)
        .values(updated_at=Product.updated_at)
        .execution_options(synchronize_session=False)
    )
    if reservation_guard.rowcount != 1:
        db.rollback()
        current = db.get(Product, payload.product_id)
        if not current or not current.is_active:
            raise HTTPException(status_code=404, detail="Подарок больше не доступен")
        raise HTTPException(status_code=409, detail="Подарок уже зарезервирован или закончился")
    order = Order(
        user_id=user.user_id,
        username=user.username,
        customer_name=user.full_name,
        product_id=product.id,
        product_name=product.name,
        price_rub=product.price_rub,
        idempotency_key=payload.idempotency_key,
        status="new",
    )
    db.add(order)
    try:
        db.commit()
    except (IntegrityError, OperationalError):
        db.rollback()
        existing = db.scalar(select(Order).where(Order.user_id == user.user_id, Order.idempotency_key == payload.idempotency_key))
        if existing:
            return existing
        raise HTTPException(status_code=409, detail="Не удалось создать заказ. Попробуйте ещё раз.") from None
    db.refresh(order)
    await notify_new_order(order)
    return order


@app.get("/api/admin/orders", response_model=list[OrderOut])
def admin_orders(
    order_id: int | None = Query(default=None, gt=0),
    _admin: TelegramUser = Depends(admin_from_init_data),
    db: Session = Depends(get_db),
):
    query = select(Order).order_by(Order.created_at.desc()).limit(500)
    if order_id:
        query = select(Order).where(Order.id == order_id)
    return db.scalars(query).all()


@app.get("/api/admin/products", response_model=list[ProductOut])
def admin_products(_admin: TelegramUser = Depends(admin_from_init_data), db: Session = Depends(get_db)):
    return [product_out(item, db) for item in db.scalars(select(Product).order_by(Product.created_at.desc())).all()]


@app.post("/api/admin/products", response_model=ProductOut, status_code=201)
def create_product(payload: ProductCreate, _admin: TelegramUser = Depends(admin_from_init_data), db: Session = Depends(get_db)):
    product = Product(**payload.model_dump(), owner_user_id=_admin.user_id)
    db.add(product)
    db.commit()
    db.refresh(product)
    return product_out(product, db)


@app.patch("/api/admin/products/{product_id}", response_model=ProductOut)
def edit_product(
    product_id: int,
    payload: ProductPatch,
    _admin: TelegramUser = Depends(admin_from_init_data),
    db: Session = Depends(get_db),
):
    product = db.get(Product, product_id)
    if not product:
        raise HTTPException(status_code=404, detail="Подарок не найден")
    for key, value in payload.model_dump(exclude_unset=True).items():
        setattr(product, key, value)
    product.updated_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(product)
    return product_out(product, db)


@app.post("/api/admin/products/{product_id}/image")
async def upload_product_image(
    product_id: int,
    image: UploadFile = File(...),
    _admin: TelegramUser = Depends(admin_from_init_data),
    db: Session = Depends(get_db),
):
    product = db.get(Product, product_id)
    if not product:
        raise HTTPException(status_code=404, detail="Подарок не найден")
    raw = await image.read(5 * 1024 * 1024 + 1)
    if len(raw) > 5 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Фото должно быть меньше 5 МБ")
    try:
        from io import BytesIO
        from PIL import Image, UnidentifiedImageError

        with Image.open(BytesIO(raw)) as source:
            if source.format not in {"JPEG", "PNG", "WEBP"}:
                raise HTTPException(status_code=415, detail="Поддерживаются JPG, PNG и WebP")
            source.verify()
        with Image.open(BytesIO(raw)) as source:
            if source.width > 12000 or source.height > 12000:
                raise HTTPException(status_code=400, detail="Слишком большое разрешение изображения")
            source.thumbnail((2400, 2400))
            if source.mode not in {"RGB", "RGBA"}:
                source = source.convert("RGBA" if "A" in source.getbands() else "RGB")
            file_name = f"{uuid.uuid4().hex}.webp"
            destination = Path(settings.upload_dir) / file_name
            source.save(destination, "WEBP", quality=88, method=5)
    except HTTPException:
        raise
    except Exception as exc:
        from PIL import UnidentifiedImageError

        if isinstance(exc, UnidentifiedImageError):
            raise HTTPException(status_code=415, detail="Файл не является изображением") from None
        logger.exception("Image processing failed")
        raise HTTPException(status_code=400, detail="Не удалось обработать изображение") from None
    old_image = product.image_path
    product.image_path = file_name
    product.telegram_file_id = None
    product.updated_at = datetime.now(timezone.utc)
    db.commit()
    if old_image:
        (Path(settings.upload_dir) / old_image).unlink(missing_ok=True)
    return {"image_url": f"/uploads/{file_name}"}


@app.delete("/api/admin/products/{product_id}", status_code=204)
def delete_product(product_id: int, _admin: TelegramUser = Depends(admin_from_init_data), db: Session = Depends(get_db)):
    product = db.get(Product, product_id)
    if not product:
        raise HTTPException(status_code=404, detail="Подарок не найден")
    image_path = product.image_path
    db.delete(product)
    db.commit()
    if image_path:
        (Path(settings.upload_dir) / image_path).unlink(missing_ok=True)


@app.patch("/api/admin/orders/{order_id}/status", response_model=OrderOut)
async def set_order_status(
    order_id: int,
    payload: OrderStatusUpdate,
    _admin: TelegramUser = Depends(admin_from_init_data),
    db: Session = Depends(get_db),
):
    order = db.get(Order, order_id)
    if not order:
        raise HTTPException(status_code=404, detail="Заказ не найден")
    if order.status == payload.status:
        if payload.status == "payment_confirmed" and not order.payment_verified:
            raise HTTPException(status_code=409, detail="Повторно подтвердить оплату нельзя")
        return order
    transitions = {
        "new": {"awaiting_payment", "cancelled"},
        "awaiting_payment": {"payment_confirmed", "cancelled"},
        "payment_confirmed": {"completed"},
        "completed": set(),
        "cancelled": set(),
    }
    if payload.status not in transitions.get(order.status, set()):
        raise HTTPException(status_code=409, detail=f"Недопустимый переход статуса: {order.status} → {payload.status}")
    if payload.status == "payment_confirmed" and not payload.payment_verified:
        raise HTTPException(status_code=400, detail="Перед подтверждением лично проверьте поступление денег")
    now = datetime.now(timezone.utc)
    if payload.status == "payment_confirmed":
        if not order.product_id:
            raise HTTPException(status_code=409, detail="Подарок удалён. Нельзя завершить этот заказ автоматически.")
        product = db.get(Product, order.product_id)
        if not product or product.quantity < 1:
            raise HTTPException(status_code=409, detail="Нет доступного остатка для подтверждения заказа")
        stock_change = db.execute(
            update(Product)
            .where(Product.id == product.id, Product.quantity > 0)
            .values(quantity=Product.quantity - 1, updated_at=now)
            .execution_options(synchronize_session=False)
        )
        if stock_change.rowcount != 1:
            db.rollback()
            raise HTTPException(status_code=409, detail="Остаток изменился. Обновите заказ и каталог.")
    changed = db.execute(
        update(Order)
        .where(Order.id == order.id, Order.status == order.status)
        .values(status=payload.status, payment_verified=payload.status == "payment_confirmed", updated_at=now)
        .execution_options(synchronize_session=False)
    )
    if changed.rowcount != 1:
        db.rollback()
        raise HTTPException(status_code=409, detail="Заказ уже изменён другим запросом. Обновите список.")
    db.commit()
    db.refresh(order)
    await notify_order_status(order)
    return order


@app.get("/api/admin/stats")
def admin_stats(_admin: TelegramUser = Depends(admin_from_init_data), db: Session = Depends(get_db)):
    products = db.scalar(select(func.count(Product.id))) or 0
    active_products = db.scalar(select(func.count(Product.id)).where(Product.is_active.is_(True))) or 0
    total_orders = db.scalar(select(func.count(Order.id))) or 0
    awaiting = db.scalar(select(func.count(Order.id)).where(Order.status.in_(["new", "awaiting_payment"]))) or 0
    completed = db.scalars(select(Order).where(Order.status.in_(["payment_confirmed", "completed"]))).all()
    return {
        "products": products,
        "active_products": active_products,
        "orders": total_orders,
        "awaiting_orders": awaiting,
        "sales": len(completed),
        "revenue_rub": sum(order.price_rub for order in completed),
    }


@app.get("/admin/")
def admin_page():
    return FileResponse(WEB_DIR / "admin" / "index.html")


@app.get("/")
def index_page():
    return FileResponse(WEB_DIR / "index.html")


app.mount("/", StaticFiles(directory=WEB_DIR, html=True), name="web")
