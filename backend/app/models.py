from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Numeric, String, Text, UniqueConstraint, func
from sqlalchemy.orm import DeclarativeBase, Mapped, declared_attr, mapped_column, relationship

from .integrations import product_url


class Base(DeclarativeBase):
    pass


class AppSetting(Base):
    __tablename__ = "app_settings"
    key: Mapped[str] = mapped_column(String(120), primary_key=True)
    value: Mapped[str] = mapped_column(Text)
    is_secret: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    subject: Mapped[str] = mapped_column(String(255), unique=True)
    email: Mapped[str] = mapped_column(String(320))
    name: Mapped[str] = mapped_column(String(255))
    grocery_provider: Mapped[str | None] = mapped_column(String(32))


class Product(Base):
    __tablename__ = "products"
    __table_args__ = (UniqueConstraint("provider", "provider_product_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    provider: Mapped[str] = mapped_column(String(32))
    provider_product_id: Mapped[str] = mapped_column(String(80))
    category: Mapped[str] = mapped_column(String(120))
    description: Mapped[str] = mapped_column(String(400))
    size: Mapped[str | None] = mapped_column(String(80))
    stock_status: Mapped[str] = mapped_column(String(32))
    price: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    unit_price: Mapped[Decimal | None] = mapped_column(Numeric(14, 6))
    product_url: Mapped[str | None] = mapped_column(String(500))


class ListItem:
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    product_id: Mapped[int | None] = mapped_column(ForeignKey("products.id"))
    name: Mapped[str] = mapped_column(String(200))
    simple_id: Mapped[str] = mapped_column(String(200))
    category: Mapped[str] = mapped_column(String(120), default="Uncategorized")
    quantity: Mapped[Decimal] = mapped_column(Numeric(12, 3), default=1)
    price: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    size: Mapped[str | None] = mapped_column(String(80))
    unit_price: Mapped[Decimal | None] = mapped_column(Numeric(14, 6))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    @declared_attr
    def product(cls) -> Mapped[Product | None]:
        return relationship(Product, viewonly=True)

    @property
    def product_url(self) -> str | None:
        product = self.product
        if not product:
            return None
        return product.product_url or product_url(product.provider, product.provider_product_id)


class PantryItem(ListItem, Base):
    __tablename__ = "pantry_items"


class GroceryItem(ListItem, Base):
    __tablename__ = "grocery_items"
    created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=func.now())


class SyncState(Base):
    __tablename__ = "sync_state"
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    lists: Mapped[dict] = mapped_column(JSON)
    snapshot: Mapped[dict] = mapped_column(JSON)
    mains: Mapped[list] = mapped_column(JSON)
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class GoogleTasksConnection(Base):
    __tablename__ = "google_tasks_connections"
    user_id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    refresh_token: Mapped[str] = mapped_column(Text)
    tasklist_id: Mapped[str | None] = mapped_column(String(255))
    tasklist_title: Mapped[str | None] = mapped_column(String(1024))
    snapshot: Mapped[dict] = mapped_column(JSON)
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AzureStandardConnection(Base):
    __tablename__ = "azure_standard_connections"
    user_id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    session_cookies: Mapped[str] = mapped_column(Text)
    session_expired: Mapped[bool] = mapped_column(Boolean, default=False)
    person_id: Mapped[str | None] = mapped_column(String(64))
    account_hint: Mapped[str | None] = mapped_column(String(64))
    history_offset: Mapped[int] = mapped_column(default=0, server_default="0")
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class AzureStandardImportedLine(Base):
    __tablename__ = "azure_standard_imported_lines"
    __table_args__ = (UniqueConstraint("user_id", "dedupe_key"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(index=True)
    dedupe_key: Mapped[str] = mapped_column(String(255))
    order_id: Mapped[str] = mapped_column(String(120))
    line_id: Mapped[str | None] = mapped_column(String(120))
    provider_product_id: Mapped[str | None] = mapped_column(String(80))
    pantry_item_id: Mapped[int | None] = mapped_column()
    quantity: Mapped[Decimal] = mapped_column(Numeric(12, 3), default=1)
    imported_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class GmailReceiptConnection(Base):
    __tablename__ = "gmail_receipt_connections"
    user_id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    refresh_token: Mapped[str] = mapped_column(Text)
    granted_scopes: Mapped[str | None] = mapped_column(Text)
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class GmailImportedReceipt(Base):
    __tablename__ = "gmail_imported_receipts"
    __table_args__ = (UniqueConstraint("user_id", "dedupe_key"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(index=True)
    message_id: Mapped[str] = mapped_column(String(255))
    dedupe_key: Mapped[str] = mapped_column(String(255))
    provider: Mapped[str] = mapped_column(String(32))
    order_id: Mapped[str | None] = mapped_column(String(120))
    item_count: Mapped[int] = mapped_column(server_default="0")
    imported_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Recipe(Base):
    __tablename__ = "recipes"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    source: Mapped[str] = mapped_column(String(120))
    url: Mapped[str | None] = mapped_column(String(2048))
    ingredients: Mapped[list[str]] = mapped_column(JSON)
    servings: Mapped[str | None] = mapped_column(String(100))
    instructions: Mapped[list[str] | None] = mapped_column(JSON(none_as_null=True))


class MealPlan(Base):
    __tablename__ = "meal_plans"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    recipe_id: Mapped[int] = mapped_column(ForeignKey("recipes.id", ondelete="CASCADE"))
    scheduled_date: Mapped[date]
    event_id: Mapped[str] = mapped_column(String(32), unique=True)
    calendar_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
