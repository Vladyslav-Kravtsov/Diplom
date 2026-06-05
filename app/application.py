from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta
from pathlib import Path
from urllib.parse import parse_qs, quote

from fastapi import FastAPI, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import case, func, inspect, or_
from sqlalchemy.exc import IntegrityError

from app.database import SessionLocal, engine
from app.models import (
    Base,
    Material,
    Order,
    Pallet,
    Product,
    ProductRecipeItem,
    ProductStockMovement,
    ProductionWriteoff,
    SupplyShipment,
    SupplyShipmentItem,
)

app = FastAPI(title="Inventory Control System")
templates = Jinja2Templates(directory="templates")

CATALOG_SEED_FILE = Path(__file__).resolve().parent.parent / "data" / "catalog_seed.json"
PRODUCTION_ORDER_STATUSES = ("Нове", "У роботі", "Готове", "Закрите")
MAX_PALLET_LABEL_CODE = 999999
SHIPMENT_STATUS_LABELS = {
    "planned": "Очікується",
    "receiving": "На прийманні",
    "verified": "Перевірена",
    "stocked": "На складі",
}
FORECAST_HORIZON_OPTIONS = (7, 14, 30)
INFINITE_RESOURCE_MATERIAL_IDS = {416405, 416415}


def bootstrap_database() -> None:
    Base.metadata.create_all(bind=engine)

    inspector = inspect(engine)
    if inspector.has_table("materials"):
        columns = {column["name"] for column in inspector.get_columns("materials")}
        if "unit_price" not in columns:
            with engine.begin() as connection:
                connection.exec_driver_sql(
                    "ALTER TABLE materials ADD COLUMN unit_price FLOAT DEFAULT 0.0"
                )

    if inspector.has_table("orders"):
        columns = {column["name"] for column in inspector.get_columns("orders")}
        with engine.begin() as connection:
            if "order_kind" not in columns:
                connection.exec_driver_sql(
                    "ALTER TABLE orders ADD COLUMN order_kind VARCHAR DEFAULT 'production'"
                )
            if "material_id" not in columns:
                connection.exec_driver_sql("ALTER TABLE orders ADD COLUMN material_id INTEGER")
            if "product_id" not in columns:
                connection.exec_driver_sql("ALTER TABLE orders ADD COLUMN product_id INTEGER")
            if "produced_quantity" not in columns:
                connection.exec_driver_sql("ALTER TABLE orders ADD COLUMN produced_quantity FLOAT")
            if "unit_price" not in columns:
                connection.exec_driver_sql(
                    "ALTER TABLE orders ADD COLUMN unit_price FLOAT DEFAULT 0.0"
                )
            if "total_price" not in columns:
                connection.exec_driver_sql(
                    "ALTER TABLE orders ADD COLUMN total_price FLOAT DEFAULT 0.0"
                )
            if "closed_at" not in columns:
                connection.exec_driver_sql("ALTER TABLE orders ADD COLUMN closed_at DATETIME")

            connection.exec_driver_sql(
                "UPDATE orders SET order_kind = 'production' WHERE order_kind IS NULL OR order_kind = ''"
            )
            connection.exec_driver_sql(
                "UPDATE orders SET unit_price = COALESCE(unit_price, 0.0), total_price = COALESCE(total_price, 0.0)"
            )

    if inspector.has_table("products"):
        columns = {column["name"] for column in inspector.get_columns("products")}
        with engine.begin() as connection:
            if "stock_packages" not in columns:
                connection.exec_driver_sql(
                    "ALTER TABLE products ADD COLUMN stock_packages FLOAT DEFAULT 0.0"
                )
            connection.exec_driver_sql(
                "UPDATE products SET stock_packages = COALESCE(stock_packages, 0.0)"
            )

    if inspector.has_table("supply_shipments"):
        columns = {column["name"] for column in inspector.get_columns("supply_shipments")}
        with engine.begin() as connection:
            if "status" not in columns:
                connection.exec_driver_sql(
                    "ALTER TABLE supply_shipments ADD COLUMN status VARCHAR DEFAULT 'planned'"
                )
            if "planned_total" not in columns:
                connection.exec_driver_sql(
                    "ALTER TABLE supply_shipments ADD COLUMN planned_total FLOAT DEFAULT 0.0"
                )
            if "actual_total" not in columns:
                connection.exec_driver_sql(
                    "ALTER TABLE supply_shipments ADD COLUMN actual_total FLOAT DEFAULT 0.0"
                )
            if "stock_posted_at" not in columns:
                connection.exec_driver_sql(
                    "ALTER TABLE supply_shipments ADD COLUMN stock_posted_at DATETIME"
                )

    if inspector.has_table("supply_shipment_items"):
        columns = {column["name"] for column in inspector.get_columns("supply_shipment_items")}
        with engine.begin() as connection:
            if "actual_quantity" not in columns:
                connection.exec_driver_sql(
                    "ALTER TABLE supply_shipment_items ADD COLUMN actual_quantity FLOAT"
                )
            if "actual_total" not in columns:
                connection.exec_driver_sql(
                    "ALTER TABLE supply_shipment_items ADD COLUMN actual_total FLOAT DEFAULT 0.0"
                )
            if "packages_count" not in columns:
                connection.exec_driver_sql(
                    "ALTER TABLE supply_shipment_items ADD COLUMN packages_count INTEGER DEFAULT 1"
                )
            if "verified_at" not in columns:
                connection.exec_driver_sql(
                    "ALTER TABLE supply_shipment_items ADD COLUMN verified_at DATETIME"
                )

    if inspector.has_table("pallets"):
        columns = {column["name"] for column in inspector.get_columns("pallets")}
        with engine.begin() as connection:
            if "supply_shipment_id" not in columns:
                connection.exec_driver_sql(
                    "ALTER TABLE pallets ADD COLUMN supply_shipment_id INTEGER"
                )
            if "supply_shipment_item_id" not in columns:
                connection.exec_driver_sql(
                    "ALTER TABLE pallets ADD COLUMN supply_shipment_item_id INTEGER"
                )
            if "remaining_quantity" not in columns:
                connection.exec_driver_sql(
                    "ALTER TABLE pallets ADD COLUMN remaining_quantity FLOAT"
                )
            connection.exec_driver_sql(
                "UPDATE pallets SET remaining_quantity = COALESCE(remaining_quantity, quantity)"
            )

    seed_catalog_from_seed_file_if_needed()
    migrate_legacy_supply_orders()
    sync_order_products_with_catalog()
    sync_product_inventory()


def seed_catalog_from_seed_file_if_needed() -> None:
    if not CATALOG_SEED_FILE.exists():
        return

    try:
        payload = json.loads(CATALOG_SEED_FILE.read_text(encoding="utf-8"))
    except Exception:
        return

    materials_payload = payload.get("materials", [])
    products_payload = payload.get("products", [])

    if not materials_payload and not products_payload:
        return

    with SessionLocal() as db:
        materials_count = db.query(func.count(Material.id_nr)).scalar() or 0
        products_count = db.query(func.count(Product.id)).scalar() or 0
        recipe_items_count = db.query(func.count(ProductRecipeItem.id)).scalar() or 0

        if materials_count > 0 or products_count > 0 or recipe_items_count > 0:
            return

        for material_payload in materials_payload:
            db.add(
                Material(
                    id_nr=material_payload["id_nr"],
                    description=material_payload.get("description", ""),
                    unit=material_payload.get("unit", ""),
                    stock=material_payload.get("stock", 0.0) or 0.0,
                    unit_price=material_payload.get("unit_price", 0.0) or 0.0,
                )
            )

        for product_payload in products_payload:
            product = Product(
                product_code=product_payload["product_code"],
                name=product_payload.get("name", ""),
                unit_price=product_payload.get("unit_price", 0.0) or 0.0,
                pack_weight_grams=product_payload.get("pack_weight_grams"),
                recipe_total_weight=product_payload.get("recipe_total_weight", 1000.0) or 1000.0,
            )

            for item_payload in product_payload.get("recipe_items", []):
                product.recipe_items.append(
                    ProductRecipeItem(
                        material_id=item_payload.get("material_id"),
                        ingredient_name=item_payload.get("ingredient_name", ""),
                        quantity=item_payload.get("quantity", 0.0) or 0.0,
                        unit=item_payload.get("unit", "кг/тонну"),
                        note=item_payload.get("note", ""),
                        position=item_payload.get("position", 0) or 0,
                    )
                )

            db.add(product)

        db.commit()


def parse_int_value(raw_value: object) -> int | None:
    if raw_value is None:
        return None

    prepared = str(raw_value).strip().replace(" ", "")
    if not prepared:
        return None

    prepared = prepared.replace(",", ".")

    try:
        return int(float(prepared))
    except ValueError:
        return None


def parse_float_value(raw_value: object, default: float = 0.0) -> float:
    if raw_value is None:
        return default

    prepared = str(raw_value).strip().replace(" ", "")
    if not prepared:
        return default

    prepared = prepared.replace(",", ".")

    try:
        return float(prepared)
    except ValueError:
        return default


def parse_date_value(raw_value: str) -> date | None:
    raw_value = raw_value.strip()
    if not raw_value:
        return None

    try:
        return date.fromisoformat(raw_value)
    except ValueError:
        return None


def parse_time_value(raw_value: str) -> time | None:
    raw_value = raw_value.strip()
    if not raw_value:
        return None

    try:
        return time.fromisoformat(raw_value)
    except ValueError:
        return None


def format_weight_label(weight_grams: float | None) -> str:
    if weight_grams is None:
        return "Не вказано"

    if abs(weight_grams - round(weight_grams)) < 0.001:
        return f"{int(round(weight_grams))} г"

    return f"{weight_grams:.2f} г"


def format_quantity_label(quantity: float | None) -> str:
    value = round((quantity or 0.0), 2)
    if abs(value - round(value)) < 0.01:
        return str(int(round(value)))
    return f"{value:.2f}"


def format_money_label(value: float | None) -> str:
    amount = round((value or 0.0), 2)
    return f"{amount:.2f}"


def is_infinite_resource(material_id: int | None) -> bool:
    return material_id in INFINITE_RESOURCE_MATERIAL_IDS


async def parse_form(request: Request) -> dict[str, str]:
    body = (await request.body()).decode("utf-8")
    parsed = parse_qs(body, keep_blank_values=True)
    return {key: values[-1].strip() if values else "" for key, values in parsed.items()}


async def parse_form_lists(request: Request) -> dict[str, list[str]]:
    body = (await request.body()).decode("utf-8")
    parsed = parse_qs(body, keep_blank_values=True)
    return {key: [value.strip() for value in values] for key, values in parsed.items()}


def redirect_with_message(path: str, message: str, kind: str = "info") -> RedirectResponse:
    encoded_message = quote(message)
    encoded_kind = quote(kind)
    separator = "&" if "?" in path else "?"
    return RedirectResponse(
        url=f"{path}{separator}message={encoded_message}&kind={encoded_kind}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


def redirect_to_product(product_id: int, message: str, kind: str = "info") -> RedirectResponse:
    encoded_message = quote(message)
    encoded_kind = quote(kind)
    return RedirectResponse(
        url=f"/products?message={encoded_message}&kind={encoded_kind}&open_product={product_id}#product-{product_id}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


def redirect_to_production_order(
    order_id: int,
    produced_packages: float | None,
    message: str,
    kind: str = "info",
) -> RedirectResponse:
    encoded_message = quote(message)
    encoded_kind = quote(kind)
    produced_query = f"&produced_packages={produced_packages}" if produced_packages is not None else ""
    return RedirectResponse(
        url=(
            f"/orders/production/{order_id}?message={encoded_message}&kind={encoded_kind}"
            f"{produced_query}#product-order-{order_id}"
        ),
        status_code=status.HTTP_303_SEE_OTHER,
    )


def parse_writeoff_overrides(raw_data: dict[str, object]) -> tuple[dict[int, dict[int, float]], list[str]]:
    overrides: dict[int, dict[int, float]] = {}
    errors: list[str] = []

    for key, raw_value in raw_data.items():
        if not key.startswith("writeoff_pallet_"):
            continue

        key_parts = key.removeprefix("writeoff_pallet_").split("_", 1)
        if len(key_parts) != 2:
            continue

        recipe_item_id = parse_int_value(key_parts[0])
        pallet_id = parse_int_value(key_parts[1])
        if recipe_item_id is None or pallet_id is None:
            continue

        prepared_value = str(raw_value).strip()
        if not prepared_value:
            continue

        quantity = parse_float_value(prepared_value, default=-1.0)
        if quantity < 0:
            errors.append("Фактичне списання не може бути від'ємним.")
            continue

        overrides.setdefault(recipe_item_id, {})[pallet_id] = round(quantity, 2)

    return overrides, errors


def next_material_id(db) -> int:
    max_id = db.query(func.max(Material.id_nr)).scalar() or 411000
    return max_id + 1


def next_order_number(db, order_kind: str = "production") -> str:
    next_id = (db.query(func.max(Order.id)).scalar() or 0) + 1
    prefix = "PRD" if order_kind == "production" else "SUP"
    return f"{prefix}-{datetime.now():%Y%m%d}-{next_id:03d}"


def next_shipment_number(db) -> str:
    next_id = (db.query(func.max(SupplyShipment.id)).scalar() or 0) + 1
    return f"TRK-{datetime.now():%Y%m%d}-{next_id:03d}"


def serialize_materials(db):
    pallet_counts = (
        db.query(
            Pallet.material_id.label("material_id"),
            func.count(Pallet.id).label("pallet_count"),
        )
        .filter(func.coalesce(Pallet.remaining_quantity, Pallet.quantity) > 0)
        .group_by(Pallet.material_id)
        .subquery()
    )

    rows = (
        db.query(
            Material,
            func.coalesce(pallet_counts.c.pallet_count, 0).label("pallet_count"),
        )
        .outerjoin(pallet_counts, pallet_counts.c.material_id == Material.id_nr)
        .order_by(Material.description.asc())
        .all()
    )

    materials = []
    for material, pallet_count in rows:
        stock_value = material.stock or 0.0
        materials.append(
            {
                "id_nr": material.id_nr,
                "description": material.description,
                "unit": material.unit or "-",
                "stock": round(stock_value, 2),
                "unit_price": round(material.unit_price or 0.0, 2),
                "inventory_value": round(stock_value * (material.unit_price or 0.0), 2),
                "pallet_count": int(pallet_count or 0),
                "status": "Є на складі" if stock_value > 0 else "Немає в наявності",
                "status_kind": "ok" if stock_value > 0 else "empty",
            }
        )

    return materials

def serialize_orders(
    db,
    order_kind: str,
    include_closed: bool | None = None,
    sort_mode: str = "created_desc",
):
    closed_filter = or_(Order.closed_at.isnot(None), Order.status == "Закрите")
    query = db.query(Order).filter(Order.order_kind == order_kind)

    if include_closed is True:
        query = query.filter(closed_filter)
    elif include_closed is False:
        query = query.filter(~closed_filter)

    if order_kind == "production" and include_closed is False and sort_mode == "due_date_asc":
        orders = query.order_by(
            case((Order.due_date.is_(None), 1), else_=0).asc(),
            Order.due_date.asc(),
            Order.created_at.desc(),
            Order.id.desc(),
        ).all()
    else:
        orders = query.order_by(
            func.coalesce(Order.closed_at, Order.created_at).desc(),
            Order.id.desc(),
        ).all()

    if order_kind == "production" and include_closed is False:
        availability_by_order_id = build_open_order_supply_statuses(db)
        for order in orders:
            availability = availability_by_order_id.get(order.id, {})
            order.supply_status_label = availability.get("label", "Не розраховано")
            order.supply_status_kind = availability.get("kind", "progress")
            order.supply_status_note = availability.get("note", "")
            order.has_supply_shortage = availability.get("has_shortage", False)

    return orders

def serialize_material_lookup(db):
    materials = db.query(Material).order_by(Material.description.asc()).all()
    return [
        {
            "id_nr": material.id_nr,
            "description": material.description,
            "unit": material.unit or "",
            "unit_price": round(material.unit_price or 0.0, 2),
        }
        for material in materials
    ]


def serialize_product_lookup(db):
    products = db.query(Product).order_by(Product.name.asc()).all()
    return [
        {
            "id": product.id,
            "name": product.name,
            "product_code": product.product_code,
        }
        for product in products
    ]


def serialize_products(db):
    materials_by_id = {
        material.id_nr: material
        for material in db.query(Material).all()
    }
    products = db.query(Product).order_by(Product.name.asc()).all()
    serialized = []

    for product in products:
        batch_cost = 0.0
        missing_pricing_count = 0
        recipe_items = []

        for item in product.recipe_items:
            material = materials_by_id.get(item.material_id) if item.material_id is not None else None
            material_name = material.description if material is not None else item.ingredient_name
            material_unit_price = round(material.unit_price or 0.0, 2) if material is not None else 0.0

            if material is None or material_unit_price <= 0:
                missing_pricing_count += 1

            line_cost = round((item.quantity or 0.0) * (material.unit_price or 0.0), 2) if material is not None else 0.0
            batch_cost += line_cost

            recipe_items.append(
                {
                    "material_id": item.material_id,
                    "ingredient_name": material_name,
                    "quantity": round(item.quantity or 0.0, 2),
                    "unit": item.unit or "кг/тонну",
                    "material_unit_price": material_unit_price,
                    "line_cost": line_cost,
                    "note": item.note or "",
                }
            )

        batch_cost = round(batch_cost, 2)
        units_per_batch = None
        cost_price = None
        total_recipe_weight = round(product.recipe_total_weight or 1000.0, 2)

        if product.pack_weight_grams and product.pack_weight_grams > 0:
            units_per_batch = round((total_recipe_weight * 1000) / product.pack_weight_grams, 2)
            if units_per_batch > 0:
                cost_price = round(batch_cost / units_per_batch, 2)

        serialized.append(
            {
                "id": product.id,
                "product_code": product.product_code,
                "name": product.name,
                "unit_price": round(product.unit_price or 0.0, 2),
                "stock_packages": round(product.stock_packages or 0.0, 2),
                "stock_packages_label": format_quantity_label(product.stock_packages),
                "cost_price": cost_price,
                "batch_cost": batch_cost,
                "pack_weight_grams": product.pack_weight_grams,
                "pack_weight_label": format_weight_label(product.pack_weight_grams),
                "units_per_batch": (
                    int(round(units_per_batch))
                    if units_per_batch is not None and abs(units_per_batch - round(units_per_batch)) < 0.01
                    else units_per_batch
                ),
                "recipe_total_weight": total_recipe_weight,
                "recipe_items": recipe_items,
                "missing_pricing_count": missing_pricing_count,
            }
        )

    return serialized


def serialize_sales_products(db):
    products = db.query(Product).order_by(Product.name.asc()).all()
    serialized = []

    for product in products:
        stock_packages = round(product.stock_packages or 0.0, 2)
        serialized.append(
            {
                "id": product.id,
                "product_code": product.product_code,
                "name": product.name,
                "unit_price": round(product.unit_price or 0.0, 2),
                "stock_packages": stock_packages,
                "stock_packages_label": format_quantity_label(stock_packages),
                "can_sell": stock_packages > 0,
            }
        )

    return serialized


def normalize_lookup_value(value: str) -> str:
    return value.strip().lower()


def resolve_product_by_name(db, product_name: str) -> Product | None:
    normalized_name = normalize_lookup_value(product_name)
    if not normalized_name:
        return None

    for product in db.query(Product).all():
        if normalize_lookup_value(product.name or "") == normalized_name:
            return product

    return None


def resolve_material(db, material_id: int | None, material_name: str) -> Material | None:
    if material_id is not None:
        material = db.get(Material, material_id)
        if material is not None:
            return material

    normalized_name = normalize_lookup_value(material_name)
    if not normalized_name:
        return None

    for material in db.query(Material).all():
        if normalize_lookup_value(material.description or "") == normalized_name:
            return material

    return None


def sync_order_products_with_catalog() -> None:
    with SessionLocal() as db:
        products_by_name = {
            normalize_lookup_value(product.name or ""): product.id
            for product in db.query(Product).all()
        }
        has_changes = False

        for order in db.query(Order).filter(Order.order_kind == "production").all():
            if order.product_id is not None:
                continue

            product_id = products_by_name.get(normalize_lookup_value(order.product_name or ""))
            if product_id is None:
                continue

            order.product_id = product_id
            has_changes = True

        if has_changes:
            db.commit()


def record_product_stock_movement(
    db,
    *,
    product: Product,
    quantity: float,
    movement_type: str,
    order: Order | None = None,
    reference_number: str = "",
    customer_name: str = "",
    created_at: datetime | None = None,
) -> None:
    quantity_value = round(quantity or 0.0, 2)
    if quantity_value <= 0:
        return

    unit_price = round(product.unit_price or 0.0, 2)
    db.add(
        ProductStockMovement(
            product_id=product.id,
            order_id=order.id if order is not None else None,
            movement_type=movement_type,
            quantity=quantity_value,
            unit_price=unit_price,
            total_price=round(quantity_value * unit_price, 2),
            reference_number=reference_number,
            customer_name=customer_name,
            created_at=created_at or datetime.utcnow(),
        )
    )


def sync_product_inventory() -> None:
    with SessionLocal() as db:
        products = db.query(Product).all()
        products_by_id = {product.id: product for product in products}
        products_by_name = {
            normalize_lookup_value(product.name or ""): product
            for product in products
        }
        existing_production_order_ids = {
            order_id
            for (order_id,) in db.query(ProductStockMovement.order_id)
            .filter(
                ProductStockMovement.order_id.isnot(None),
                ProductStockMovement.movement_type == "production",
            )
            .all()
            if order_id is not None
        }

        has_changes = False
        closed_orders = (
            db.query(Order)
            .filter(Order.order_kind == "production", Order.closed_at.isnot(None))
            .order_by(Order.closed_at.asc(), Order.id.asc())
            .all()
        )

        for order in closed_orders:
            if order.id in existing_production_order_ids:
                continue

            product = resolve_order_product(order, products_by_id, products_by_name)
            produced_packages = round(
                order.produced_quantity if order.produced_quantity is not None else (order.quantity or 0.0),
                2,
            )

            if product is None or produced_packages <= 0:
                continue

            if order.product_id is None:
                order.product_id = product.id

            record_product_stock_movement(
                db,
                product=product,
                quantity=produced_packages,
                movement_type="production",
                order=order,
                reference_number=order.order_number,
                customer_name=order.customer_name or "",
                created_at=order.closed_at or order.created_at,
            )
            has_changes = True

        movement_totals: dict[int, float] = {}
        for movement in db.query(ProductStockMovement).all():
            sign = 1.0 if movement.movement_type == "production" else -1.0
            movement_totals[movement.product_id] = round(
                movement_totals.get(movement.product_id, 0.0) + (movement.quantity or 0.0) * sign,
                2,
            )

        for product in products:
            target_stock = round(max(0.0, movement_totals.get(product.id, 0.0)), 2)
            current_stock = round(product.stock_packages or 0.0, 2)
            if abs(target_stock - current_stock) > 0.009:
                product.stock_packages = target_stock
                has_changes = True

        if has_changes:
            db.commit()


def product_units_per_batch(product: Product | None) -> float | None:
    if product is None:
        return None

    if not product.pack_weight_grams or product.pack_weight_grams <= 0:
        return None

    total_recipe_weight = product.recipe_total_weight or 0.0
    if total_recipe_weight <= 0:
        return None

    units_per_batch = (total_recipe_weight * 1000) / product.pack_weight_grams
    if units_per_batch <= 0:
        return None

    return units_per_batch


def pallet_available_quantity(pallet: Pallet) -> float:
    return round(
        (pallet.remaining_quantity if pallet.remaining_quantity is not None else pallet.quantity) or 0.0,
        2,
    )


def group_order_writeoffs(order: Order):
    grouped: dict[int, dict[str, object]] = {}

    for writeoff in order.production_writeoffs:
        unit_label = (
            writeoff.material.unit
            if writeoff.material is not None and (writeoff.material.unit or "").strip()
            else "кг"
        )
        line = grouped.setdefault(
            writeoff.material_id,
            {
                "material_id": writeoff.material_id,
                "material_name": writeoff.material_name,
                "required_quantity": 0.0,
                "unit": unit_label,
                "pallet_allocations": [],
                "shortage": 0.0,
                "available_quantity": 0.0,
                "has_material_link": True,
            },
        )
        line["required_quantity"] = round(line["required_quantity"] + (writeoff.quantity or 0.0), 2)
        line["pallet_allocations"].append(
            {
                "pallet_id": writeoff.pallet_id,
                "pallet_code": writeoff.pallet_code,
                "quantity": round(writeoff.quantity or 0.0, 2),
            }
        )

    return list(grouped.values())


def resolve_order_product(
    order: Order,
    products_by_id: dict[int, Product],
    products_by_name: dict[str, Product],
) -> Product | None:
    if order.product is not None:
        return order.product

    if order.product_id is not None:
        product = products_by_id.get(order.product_id)
        if product is not None:
            return product

    return products_by_name.get(normalize_lookup_value(order.product_name or ""))


def required_material_quantity_for_order(order: Order, product: Product, material_id: int) -> float:
    units_per_batch = product_units_per_batch(product)
    if units_per_batch is None:
        return 0.0

    planned_packages = order.quantity or 0.0
    if planned_packages <= 0:
        return 0.0

    scale = planned_packages / units_per_batch
    required_quantity = 0.0

    for item in product.recipe_items:
        if item.material_id != material_id:
            continue

        required_quantity += (item.quantity or 0.0) * scale

    return round(required_quantity, 2)


def build_open_order_supply_statuses(db):
    closed_filter = or_(Order.closed_at.isnot(None), Order.status == "Закрите")
    active_orders = (
        db.query(Order)
        .filter(Order.order_kind == "production")
        .filter(~closed_filter)
        .order_by(Order.created_at.asc(), Order.id.asc())
        .all()
    )
    products = db.query(Product).all()
    products_by_id = {product.id: product for product in products}
    products_by_name = {
        normalize_lookup_value(product.name or ""): product
        for product in products
    }
    materials_by_id = {
        material.id_nr: material
        for material in db.query(Material).all()
    }
    pallets_by_material_id: dict[int, list[dict[str, float]]] = {}

    pallets = (
        db.query(Pallet)
        .filter(func.coalesce(Pallet.remaining_quantity, Pallet.quantity) > 0)
        .order_by(Pallet.material_id.asc(), Pallet.received_at.asc(), Pallet.id.asc())
        .all()
    )

    for pallet in pallets:
        pallets_by_material_id.setdefault(pallet.material_id, []).append(
            {
                "remaining_quantity": pallet_available_quantity(pallet),
            }
        )

    statuses_by_order_id = {}

    for order in active_orders:
        product = resolve_order_product(order, products_by_id, products_by_name)
        if product is None:
            statuses_by_order_id[order.id] = {
                "label": "Не розраховано",
                "kind": "progress",
                "note": "Товар не знайдено в каталозі",
                "has_shortage": False,
            }
            continue

        units_per_batch = product_units_per_batch(product)
        if units_per_batch is None:
            statuses_by_order_id[order.id] = {
                "label": "Не розраховано",
                "kind": "progress",
                "note": "У товару не задано фасування",
                "has_shortage": False,
            }
            continue

        planned_packages = order.quantity or 0.0
        if planned_packages <= 0:
            statuses_by_order_id[order.id] = {
                "label": "Не розраховано",
                "kind": "progress",
                "note": "Не задано кількість пакетів",
                "has_shortage": False,
            }
            continue

        scale = planned_packages / units_per_batch
        shortage_materials: list[str] = []

        for item in product.recipe_items:
            required_quantity = round((item.quantity or 0.0) * scale, 2)
            if required_quantity <= 0:
                continue

            material = materials_by_id.get(item.material_id) if item.material_id is not None else None
            material_name = material.description if material is not None else item.ingredient_name
            if material is None:
                shortage_materials.append(material_name or "Невідома сировина")
                continue

            material_pallets = pallets_by_material_id.setdefault(material.id_nr, [])
            remaining_need = required_quantity

            for pallet_state in material_pallets:
                available_quantity = round(pallet_state["remaining_quantity"], 2)
                if available_quantity <= 0 or remaining_need <= 0:
                    continue

                allocated_quantity = round(min(available_quantity, remaining_need), 2)
                if allocated_quantity <= 0:
                    continue

                pallet_state["remaining_quantity"] = round(
                    available_quantity - allocated_quantity,
                    2,
                )
                remaining_need = round(remaining_need - allocated_quantity, 2)

            if remaining_need > 0:
                shortage_materials.append(material_name or f"IdNr {material.id_nr}")

        if shortage_materials:
            unique_shortages = list(dict.fromkeys(shortage_materials))
            preview = ", ".join(unique_shortages[:2])
            if len(unique_shortages) > 2:
                preview = f"{preview} та ще {len(unique_shortages) - 2}"

            statuses_by_order_id[order.id] = {
                "label": "Дефіцит",
                "kind": "empty",
                "note": f"Бракує: {preview}",
                "has_shortage": True,
            }
        else:
            statuses_by_order_id[order.id] = {
                "label": "Без дефіциту",
                "kind": "ok",
                "note": "Сировини вистачає",
                "has_shortage": False,
            }

    return statuses_by_order_id


def build_material_reservations(db, material_id: int, pallets: list[Pallet]):
    reservation_by_pallet_id = {pallet.id: 0.0 for pallet in pallets}
    projected_by_pallet_id = {pallet.id: pallet_available_quantity(pallet) for pallet in pallets}
    products = db.query(Product).all()
    products_by_id = {product.id: product for product in products}
    products_by_name = {
        normalize_lookup_value(product.name or ""): product
        for product in products
    }
    closed_filter = or_(Order.closed_at.isnot(None), Order.status == "Закрите")
    active_orders = (
        db.query(Order)
        .filter(Order.order_kind == "production")
        .filter(~closed_filter)
        .order_by(Order.created_at.asc(), Order.id.asc())
        .all()
    )

    total_reserved_quantity = 0.0
    orders_reserving = 0

    for order in active_orders:
        product = resolve_order_product(order, products_by_id, products_by_name)
        if product is None:
            continue

        remaining_need = required_material_quantity_for_order(order, product, material_id)
        if remaining_need <= 0:
            continue

        orders_reserving += 1
        order_reserved = 0.0

        for pallet in pallets:
            available_quantity = projected_by_pallet_id.get(pallet.id, 0.0)
            if available_quantity <= 0 or remaining_need <= 0:
                continue

            allocated_quantity = round(min(available_quantity, remaining_need), 2)
            if allocated_quantity <= 0:
                continue

            reservation_by_pallet_id[pallet.id] = round(
                reservation_by_pallet_id[pallet.id] + allocated_quantity,
                2,
            )
            projected_by_pallet_id[pallet.id] = round(
                available_quantity - allocated_quantity,
                2,
            )
            remaining_need = round(remaining_need - allocated_quantity, 2)
            order_reserved = round(order_reserved + allocated_quantity, 2)

        total_reserved_quantity = round(total_reserved_quantity + order_reserved, 2)

    return {
        "reservation_by_pallet_id": reservation_by_pallet_id,
        "projected_by_pallet_id": projected_by_pallet_id,
        "total_reserved_quantity": total_reserved_quantity,
        "orders_reserving": orders_reserving,
    }


def serialize_order_history(db):
    history_orders = serialize_orders(db, "production", include_closed=True)
    serialized = []

    for order in history_orders:
        writeoff_lines = group_order_writeoffs(order)
        total_writeoff_quantity = round(
            sum(line["required_quantity"] for line in writeoff_lines),
            2,
        )
        total_pallets_used = sum(len(line["pallet_allocations"]) for line in writeoff_lines)

        serialized.append(
            {
                "order": order,
                "writeoff_lines": writeoff_lines,
                "produced_packages": round(
                    order.produced_quantity if order.produced_quantity is not None else (order.quantity or 0.0),
                    2,
                ),
                "closed_at": order.closed_at or order.created_at,
                "materials_count": len(writeoff_lines),
                "total_writeoff_quantity": total_writeoff_quantity,
                "total_pallets_used": total_pallets_used,
            }
        )

    return serialized


def serialize_supply_history(db):
    return serialize_supply_shipments(db, include_stocked=True)


def build_production_order_plan(
    db,
    order: Order,
    produced_packages: float,
    writeoff_overrides: dict[int, dict[int, float]] | None = None,
):
    product = order.product or (db.get(Product, order.product_id) if order.product_id is not None else None)
    if product is None:
        product = resolve_product_by_name(db, order.product_name or "")
        if product is not None and order.product_id is None:
            order.product_id = product.id
            db.commit()

    writeoff_overrides = writeoff_overrides or {}

    result = {
        "product": product,
        "produced_packages": round(produced_packages, 2),
        "units_per_batch": None,
        "recipe_lines": [],
        "has_shortages": False,
        "can_close": False,
        "error": "",
    }

    if product is None:
        result["error"] = "Для цього замовлення не знайдено товар у каталозі."
        return result

    units_per_batch = product_units_per_batch(product)
    result["units_per_batch"] = round(units_per_batch, 2) if units_per_batch is not None else None

    if units_per_batch is None:
        result["error"] = "У товару не задано коректне фасування, тому підбір палет неможливий."
        return result

    if produced_packages <= 0:
        result["error"] = "Кількість виготовлених пакетів має бути більшою за нуль."
        return result

    scale = produced_packages / units_per_batch
    recipe_lines = []
    has_shortages = False

    for item in product.recipe_items:
        recipe_quantity = round((item.quantity or 0.0) * scale, 2)
        line_overrides = writeoff_overrides.get(item.id, {})
        material = db.get(Material, item.material_id) if item.material_id is not None else None
        line = {
            "recipe_item_id": item.id,
            "material_id": item.material_id,
            "material_name": material.description if material is not None else item.ingredient_name,
            "recipe_quantity": recipe_quantity,
            "writeoff_quantity": 0.0,
            "required_quantity": 0.0,
            "unit": (material.unit or "").strip() if material is not None and (material.unit or "").strip() else (item.unit or "кг"),
            "available_quantity": 0.0,
            "remaining_after_writeoff": 0.0,
            "shortage": 0.0,
            "pallet_allocations": [],
            "has_material_link": material is not None,
            "has_explicit_pallet_values": bool(line_overrides),
            "is_manual_override": False,
            "variance_quantity": 0.0,
            "variance_abs": 0.0,
        }

        if material is None:
            line["shortage"] = recipe_quantity
            has_shortages = True
            recipe_lines.append(line)
            continue

        pallets = (
            db.query(Pallet)
            .filter(
                Pallet.material_id == material.id_nr,
                func.coalesce(Pallet.remaining_quantity, Pallet.quantity) > 0,
            )
            .order_by(Pallet.received_at.asc(), Pallet.id.asc())
            .all()
        )

        line["available_quantity"] = round(sum(pallet_available_quantity(pallet) for pallet in pallets), 2)
        remaining_need = recipe_quantity

        for pallet in pallets:
            available_quantity = pallet_available_quantity(pallet)
            if remaining_need <= 0 or available_quantity <= 0:
                continue

            base_quantity = round(min(available_quantity, remaining_need), 2)
            if base_quantity <= 0:
                continue

            quantity = round(line_overrides.get(pallet.id, base_quantity), 2)
            if abs(quantity - base_quantity) > 0.009:
                line["is_manual_override"] = True

            line["pallet_allocations"].append(
                {
                    "pallet_id": pallet.id,
                    "pallet_code": pallet.pallet_code or f"PAL-{pallet.id}",
                    "base_quantity": base_quantity,
                    "quantity": quantity,
                    "available_quantity": available_quantity,
                    "is_manual_override": abs(quantity - base_quantity) > 0.009,
                }
            )
            remaining_need = round(remaining_need - base_quantity, 2)

        line["writeoff_quantity"] = round(
            sum(allocation["quantity"] for allocation in line["pallet_allocations"]),
            2,
        )
        line["required_quantity"] = line["writeoff_quantity"]
        line["variance_quantity"] = round(line["writeoff_quantity"] - recipe_quantity, 2)
        line["variance_abs"] = abs(line["variance_quantity"])
        line["remaining_after_writeoff"] = round(
            max(0.0, line["available_quantity"] - line["writeoff_quantity"]),
            2,
        )

        line["shortage"] = round(
            sum(
                max(0.0, allocation["quantity"] - allocation["available_quantity"])
                for allocation in line["pallet_allocations"]
            ),
            2,
        )

        if not line["pallet_allocations"] and recipe_quantity > 0:
            line["shortage"] = recipe_quantity
        elif not line["has_explicit_pallet_values"] and remaining_need > 0:
            line["shortage"] = max(line["shortage"], round(remaining_need, 2))

        if line["shortage"] > 0:
            has_shortages = True

        recipe_lines.append(line)

    result["recipe_lines"] = recipe_lines
    result["has_shortages"] = has_shortages
    result["can_close"] = not has_shortages and not order.closed_at and not result["error"]
    return result


def build_production_order_detail_context(
    db,
    order: Order,
    produced_packages_input: str | float | None = None,
    writeoff_overrides: dict[int, dict[int, float]] | None = None,
):
    if isinstance(produced_packages_input, str):
        default_packages = (
            parse_float_value(produced_packages_input, default=-1.0)
            if produced_packages_input.strip()
            else (order.produced_quantity if order.produced_quantity is not None else order.quantity)
        )
    elif produced_packages_input is None:
        default_packages = order.produced_quantity if order.produced_quantity is not None else order.quantity
    else:
        default_packages = float(produced_packages_input)

    if default_packages <= 0:
        default_packages = order.produced_quantity if order.produced_quantity is not None else order.quantity

    if order.closed_at:
        plan = build_production_order_plan(db, order, order.produced_quantity or order.quantity)
        plan["recipe_lines"] = group_order_writeoffs(order)
        plan["has_shortages"] = False
        plan["can_close"] = False
        plan["error"] = ""
        produced_packages_value = order.produced_quantity or order.quantity
    else:
        plan = build_production_order_plan(db, order, default_packages, writeoff_overrides)
        produced_packages_value = default_packages

    return {
        "order": order,
        "product": plan["product"],
        "product_pack_weight_label": format_weight_label(plan["product"].pack_weight_grams) if plan["product"] else "Не вказано",
        "plan": plan,
        "produced_packages": round(produced_packages_value, 2),
    }


def render_production_order_detail_response(
    request: Request,
    db,
    order: Order,
    produced_packages_input: str | float | None = None,
    writeoff_overrides: dict[int, dict[int, float]] | None = None,
    message: str = "",
    kind: str = "info",
):
    return render_template(
        request,
        "production_order_detail.html",
        active_page="orders",
        message=message,
        kind=kind,
        **build_production_order_detail_context(
            db,
            order,
            produced_packages_input=produced_packages_input,
            writeoff_overrides=writeoff_overrides,
        ),
    )


def serialize_supply_shipments(db, include_stocked: bool | None = None):
    pallets_by_shipment_item = {}
    linked_pallets = (
        db.query(Pallet)
        .filter(Pallet.supply_shipment_id.isnot(None), Pallet.supply_shipment_item_id.isnot(None))
        .order_by(Pallet.received_at.asc(), Pallet.id.asc())
        .all()
    )

    for pallet in linked_pallets:
        pallets_by_shipment_item.setdefault(pallet.supply_shipment_item_id, []).append(pallet)

    query = db.query(SupplyShipment)

    if include_stocked is True:
        query = query.filter(SupplyShipment.status == "stocked")
    elif include_stocked is False:
        query = query.filter(SupplyShipment.status != "stocked")

    if include_stocked is True:
        shipments = query.order_by(
            func.coalesce(SupplyShipment.stock_posted_at, SupplyShipment.created_at).desc(),
            SupplyShipment.arrival_date.desc(),
            SupplyShipment.arrival_time.desc(),
            SupplyShipment.created_at.desc(),
        ).all()
    else:
        shipments = query.order_by(
            SupplyShipment.arrival_date.desc(),
            SupplyShipment.arrival_time.desc(),
            SupplyShipment.created_at.desc(),
        ).all()

    serialized = []
    for shipment in shipments:
        lines = []
        planned_total = 0.0
        actual_total = 0.0
        all_verified = True

        for item in shipment.items:
            planned_line_total = round(item.total_price or 0.0, 2)
            actual_quantity = item.actual_quantity
            actual_line_total = round(item.actual_total or 0.0, 2)
            is_verified = item.verified_at is not None
            difference = None if actual_quantity is None else round(actual_quantity - (item.quantity or 0.0), 2)
            generated_labels = [
                {
                    "label_code": pallet.pallet_code,
                    "quantity": round(pallet.quantity or 0.0, 2),
                }
                for pallet in pallets_by_shipment_item.get(item.id, [])
            ]

            planned_total += planned_line_total
            actual_total += actual_line_total if is_verified else 0.0
            if not is_verified:
                all_verified = False

            lines.append(
                {
                    "id": item.id,
                    "material_id": item.material_id,
                    "material_name": item.material_name,
                    "unit": item.unit or "-",
                    "planned_quantity": round(item.quantity or 0.0, 2),
                    "actual_quantity": round(actual_quantity, 2) if actual_quantity is not None else None,
                    "unit_price": round(item.unit_price or 0.0, 2),
                    "planned_total": planned_line_total,
                    "actual_total": actual_line_total,
                    "difference": difference,
                    "packages_count": int(item.packages_count or 1),
                    "is_verified": is_verified,
                    "verified_at": item.verified_at,
                    "generated_labels": generated_labels,
                }
            )

        status_label = SHIPMENT_STATUS_LABELS.get(shipment.status or "planned", shipment.status or "planned")
        status_kind = "new"
        if shipment.status == "receiving":
            status_kind = "progress"
        elif shipment.status == "verified":
            status_kind = "ok"
        elif shipment.status == "stocked":
            status_kind = "ready"

        serialized.append(
            {
                "shipment": shipment,
                "lines": lines,
                "items_count": len(lines),
                "planned_total": round(planned_total, 2),
                "actual_total": round(actual_total, 2),
                "status_label": status_label,
                "status_kind": status_kind,
                "all_verified": all_verified and len(lines) > 0,
                "is_stocked": shipment.status == "stocked",
            }
        )

    return serialized


def recompute_shipment_totals(shipment: SupplyShipment) -> None:
    shipment.planned_total = round(sum((item.total_price or 0.0) for item in shipment.items), 2)
    shipment.actual_total = round(
        sum((item.actual_total or 0.0) for item in shipment.items if item.verified_at is not None),
        2,
    )

    if shipment.status == "stocked":
        return

    if shipment.items and all(item.verified_at is not None for item in shipment.items):
        shipment.status = "verified"
    elif any(item.verified_at is not None or item.actual_quantity is not None for item in shipment.items):
        shipment.status = "receiving"
    else:
        shipment.status = "planned"


def split_quantity(total_quantity: float, parts: int) -> list[float]:
    if parts <= 1:
        return [round(total_quantity, 2)]

    base = round(total_quantity / parts, 2)
    quantities = [base for _ in range(parts)]
    quantities[-1] = round(total_quantity - sum(quantities[:-1]), 2)
    return quantities


def generate_pallet_labels(db, count: int) -> list[str]:
    if count <= 0:
        return []

    pallet_codes = [
        code
        for (code,) in db.query(Pallet.pallet_code).filter(Pallet.pallet_code.isnot(None)).all()
        if code and len(code) == 6 and code.isdigit()
    ]
    used_codes = {int(code) for code in pallet_codes}

    if len(used_codes) + count > MAX_PALLET_LABEL_CODE:
        raise ValueError("У діапазоні 000001-999999 більше немає вільних label-кодів.")

    start = ((max(used_codes) if used_codes else 0) % MAX_PALLET_LABEL_CODE) + 1
    current = start
    attempts = 0
    generated: list[str] = []

    while len(generated) < count and attempts < MAX_PALLET_LABEL_CODE:
        if current not in used_codes:
            used_codes.add(current)
            generated.append(f"{current:06d}")

        current = (current % MAX_PALLET_LABEL_CODE) + 1
        attempts += 1

    if len(generated) < count:
        raise ValueError("Не вдалося згенерувати потрібну кількість унікальних label-кодів.")

    return generated


def migrate_legacy_supply_orders() -> None:
    with SessionLocal() as db:
        existing_shipments = db.query(func.count(SupplyShipment.id)).scalar() or 0
        legacy_supply_orders = db.query(Order).filter(Order.order_kind == "supply").all()

        if existing_shipments > 0 or not legacy_supply_orders:
            return

        materials = {material.id_nr: material for material in db.query(Material).all()}

        for order in legacy_supply_orders:
            material_id_for_item = order.material_id or next(iter(materials.keys()), None)
            if material_id_for_item is None:
                continue

            shipment = SupplyShipment(
                shipment_number=order.order_number,
                supplier_name=order.customer_name,
                arrival_date=order.due_date or order.created_at.date(),
                arrival_time=(order.created_at.time().replace(second=0, microsecond=0) if order.created_at else time(9, 0)),
                notes=order.notes or "Перенесено зі старого формату замовлень",
                created_at=order.created_at,
            )

            material = materials.get(material_id_for_item)
            unit_label = material.unit if material and material.unit else ""

            shipment.items.append(
                SupplyShipmentItem(
                    material_id=material_id_for_item,
                    material_name=order.product_name,
                    unit=unit_label,
                    quantity=order.quantity or 0.0,
                    actual_quantity=None,
                    unit_price=order.unit_price or 0.0,
                    total_price=order.total_price or 0.0,
                    actual_total=0.0,
                    packages_count=1,
                )
            )

            recompute_shipment_totals(shipment)
            db.add(shipment)

        db.commit()


def build_order_submenu(active_kind: str):
    return [
        {
            "title": "Історія замовлень",
            "subtitle": "Усі виконані замовлення та списані матеріали",
            "href": "/orders/history",
            "active": active_kind == "history",
        },
        {
            "title": "Замовлення до виробництва",
            "subtitle": "Продукт, який ми виготовляємо",
            "href": "/orders/production",
            "active": active_kind == "production",
        },
        {
            "title": "Замовлення виробництва",
            "subtitle": "Фури з сировиною, які їдуть до нас",
            "href": "/orders/supply",
            "active": active_kind == "supply",
        },
    ]


def serialize_pallet_search_results(db, material: Material):
    pallets = (
        db.query(Pallet)
        .filter(Pallet.material_id == material.id_nr)
        .filter(func.coalesce(Pallet.remaining_quantity, Pallet.quantity) > 0)
        .order_by(Pallet.received_at.asc(), Pallet.id.asc())
        .all()
    )
    reservations = build_material_reservations(db, material.id_nr, pallets)

    total_actual_quantity = 0.0
    total_projected_quantity = 0.0
    serialized = []
    unit_label = (material.unit or "").strip() or "-"

    for pallet in pallets:
        current_quantity = pallet_available_quantity(pallet)
        reserved_quantity = round(
            reservations["reservation_by_pallet_id"].get(pallet.id, 0.0),
            2,
        )
        projected_quantity = round(
            max(0.0, reservations["projected_by_pallet_id"].get(pallet.id, current_quantity)),
            2,
        )
        total_actual_quantity += current_quantity
        total_projected_quantity += projected_quantity
        serialized.append(
            {
                "id": pallet.id,
                "pallet_code": pallet.pallet_code or f"PAL-{pallet.id}",
                "actual_quantity": round(current_quantity, 2),
                "reserved_quantity": reserved_quantity,
                "projected_quantity": projected_quantity,
                "unit": unit_label,
                "received_at": pallet.received_at,
            }
        )

    return {
        "material_id": material.id_nr,
        "material_name": material.description or "",
        "unit": unit_label,
        "total_actual_quantity": round(total_actual_quantity, 2),
        "total_reserved_quantity": reservations["total_reserved_quantity"],
        "total_projected_quantity": round(total_projected_quantity, 2),
        "orders_reserving": reservations["orders_reserving"],
        "pallet_count": len(serialized),
        "pallets": serialized,
    }


def serialize_all_pallets(db):
    pallets = (
        db.query(Pallet)
        .order_by(Pallet.received_at.desc(), Pallet.id.desc())
        .all()
    )
    materials_by_id = {
        material.id_nr: material
        for material in db.query(Material).all()
    }
    pallets_by_material_id: dict[int, list[Pallet]] = {}

    for pallet in pallets:
        pallets_by_material_id.setdefault(pallet.material_id, []).append(pallet)

    reservation_by_pallet_id: dict[int, float] = {}
    projected_by_pallet_id: dict[int, float] = {}

    for material_id, material_pallets in pallets_by_material_id.items():
        reservations = build_material_reservations(db, material_id, material_pallets)
        reservation_by_pallet_id.update(reservations["reservation_by_pallet_id"])
        projected_by_pallet_id.update(reservations["projected_by_pallet_id"])

    serialized = []

    for pallet in pallets:
        material = materials_by_id.get(pallet.material_id)
        unit_label = (material.unit or "").strip() if material is not None and (material.unit or "").strip() else "-"
        current_quantity = pallet_available_quantity(pallet)
        serialized.append(
            {
                "id": pallet.id,
                "pallet_code": pallet.pallet_code or f"PAL-{pallet.id}",
                "material_id": pallet.material_id,
                "material_name": material.description if material is not None else "Невідома сировина",
                "actual_quantity": round(current_quantity, 2),
                "reserved_quantity": round(reservation_by_pallet_id.get(pallet.id, 0.0), 2),
                "projected_quantity": round(
                    max(0.0, projected_by_pallet_id.get(pallet.id, current_quantity)),
                    2,
                ),
                "unit": unit_label,
                "received_at": pallet.received_at,
            }
        )

    return serialized


def normalize_forecast_mode(raw_mode: str) -> str:
    if raw_mode == "sales":
        return "sales"
    return "purchases"


def normalize_horizon_days(raw_value: str | int | None) -> int:
    value = parse_int_value(raw_value)
    return value if value in FORECAST_HORIZON_OPTIONS else 14


def build_forecasting_href(mode: str, horizon_days: int, sales_product_id: int | None = None) -> str:
    href = f"/forecasting?mode={mode}&horizon_days={horizon_days}"
    if mode == "sales" and sales_product_id is not None:
        href = f"{href}&sales_product_id={sales_product_id}"
    return href


def build_forecasting_submenu(
    active_mode: str,
    horizon_days: int,
    sales_product_id: int | None = None,
):
    return [
        {
            "title": "Закупівлі",
            "subtitle": "Що треба докупити під план",
            "href": build_forecasting_href("purchases", horizon_days),
            "active": active_mode == "purchases",
        },
        {
            "title": "Продажі",
            "subtitle": "Лідери, аутсайдери і динаміка по товарах",
            "href": build_forecasting_href("sales", horizon_days, sales_product_id),
            "active": active_mode == "sales",
        },
    ]


def collect_order_material_requirements(
    order: Order,
    product: Product,
    materials_by_id: dict[int, Material],
):
    units_per_batch = product_units_per_batch(product)
    if units_per_batch is None:
        return {
            "requirements": [],
            "issues": ["У товару не задано фасування, тому попит не можна порахувати."],
        }

    planned_packages = order.quantity or 0.0
    if planned_packages <= 0:
        return {
            "requirements": [],
            "issues": ["У замовленні не задано коректну кількість пакетів."],
        }

    scale = planned_packages / units_per_batch
    aggregated: dict[int, dict[str, object]] = {}
    issues: list[str] = []

    for item in product.recipe_items:
        quantity = round((item.quantity or 0.0) * scale, 2)
        if quantity <= 0:
            continue

        if item.material_id is None:
            issues.append(f"Інгредієнт {item.ingredient_name or 'без назви'} не прив'язаний до сировини.")
            continue

        material = materials_by_id.get(item.material_id)
        if material is None:
            issues.append(f"Сировину IdNr {item.material_id} не знайдено у довіднику.")
            continue

        line = aggregated.setdefault(
            material.id_nr,
            {
                "material_id": material.id_nr,
                "material_name": material.description or item.ingredient_name,
                "unit": (material.unit or "").strip() or (item.unit or "кг"),
                "quantity": 0.0,
            },
        )
        line["quantity"] = round(line["quantity"] + quantity, 2)

    return {
        "requirements": list(aggregated.values()),
        "issues": issues,
    }


def build_material_forecast_dataset(db, horizon_days: int):
    today = date.today()
    horizon_end = today + timedelta(days=horizon_days)
    materials = db.query(Material).order_by(Material.description.asc()).all()
    materials_by_id = {material.id_nr: material for material in materials}
    products = db.query(Product).all()
    products_by_id = {product.id: product for product in products}
    products_by_name = {
        normalize_lookup_value(product.name or ""): product
        for product in products
    }

    active_orders = (
        db.query(Order)
        .filter(Order.order_kind == "production")
        .filter(or_(Order.closed_at.is_(None), Order.status != "Закрите"))
        .all()
    )
    active_orders.sort(
        key=lambda order: (
            order.due_date is None,
            order.due_date or horizon_end,
            order.created_at,
            order.id,
        )
    )

    rows_by_material_id: dict[int, dict[str, object]] = {}
    issues: list[str] = []
    included_orders_count = 0

    def ensure_row(material: Material):
        return rows_by_material_id.setdefault(
            material.id_nr,
            {
                "material_id": material.id_nr,
                "material_name": material.description or "",
                "unit": (material.unit or "").strip() or "кг",
                "stock_quantity": round(material.stock or 0.0, 2),
                "unit_price": round(material.unit_price or 0.0, 2),
                "incoming_quantity": 0.0,
                "demand_quantity": 0.0,
                "projected_balance": round(material.stock or 0.0, 2),
                "shortage_quantity": 0.0,
                "recommended_purchase_quantity": 0.0,
                "recommended_purchase_cost": 0.0,
                "orders_count": 0,
                "order_numbers": [],
                "shipment_numbers": [],
                "earliest_due_date": None,
                "status_label": "OK",
                "status_kind": "ok",
            },
        )

    for order in active_orders:
        if order.due_date is not None and order.due_date > horizon_end:
            continue

        product = resolve_order_product(order, products_by_id, products_by_name)
        if product is None:
            issues.append(f"{order.order_number}: товар не знайдено в каталозі.")
            continue

        requirements = collect_order_material_requirements(order, product, materials_by_id)
        included_orders_count += 1

        for issue in requirements["issues"]:
            issues.append(f"{order.order_number}: {issue}")

        for requirement in requirements["requirements"]:
            material = materials_by_id.get(requirement["material_id"])
            if material is None:
                continue

            row = ensure_row(material)
            row["demand_quantity"] = round(row["demand_quantity"] + requirement["quantity"], 2)
            if order.order_number not in row["order_numbers"]:
                row["order_numbers"].append(order.order_number)
            row["orders_count"] = len(row["order_numbers"])
            if order.due_date is not None and (
                row["earliest_due_date"] is None or order.due_date < row["earliest_due_date"]
            ):
                row["earliest_due_date"] = order.due_date

    incoming_shipments = (
        db.query(SupplyShipment)
        .filter(SupplyShipment.status != "stocked")
        .all()
    )
    included_shipments_count = 0

    for shipment in incoming_shipments:
        if shipment.arrival_date > horizon_end:
            continue

        included_shipments_count += 1
        for item in shipment.items:
            material = materials_by_id.get(item.material_id)
            if material is None:
                issues.append(f"{shipment.shipment_number}: сировину IdNr {item.material_id} не знайдено у довіднику.")
                continue

            incoming_quantity = item.actual_quantity if item.actual_quantity is not None else (item.quantity or 0.0)
            incoming_quantity = round(incoming_quantity or 0.0, 2)
            if incoming_quantity <= 0:
                continue

            row = ensure_row(material)
            row["incoming_quantity"] = round(row["incoming_quantity"] + incoming_quantity, 2)
            if shipment.shipment_number not in row["shipment_numbers"]:
                row["shipment_numbers"].append(shipment.shipment_number)

    rows = []
    total_demand = 0.0
    total_incoming = 0.0
    total_purchase_value = 0.0
    deficit_materials = 0

    for row in rows_by_material_id.values():
        row["projected_balance"] = round(
            row["stock_quantity"] + row["incoming_quantity"] - row["demand_quantity"],
            2,
        )
        row["shortage_quantity"] = round(max(0.0, -row["projected_balance"]), 2)
        row["recommended_purchase_quantity"] = row["shortage_quantity"]
        row["recommended_purchase_cost"] = round(
            row["recommended_purchase_quantity"] * row["unit_price"],
            2,
        )
        row["orders_preview"] = ", ".join(row["order_numbers"][:2]) if row["order_numbers"] else "—"
        if len(row["order_numbers"]) > 2:
            row["orders_preview"] = f"{row['orders_preview']} та ще {len(row['order_numbers']) - 2}"
        row["shipments_preview"] = ", ".join(row["shipment_numbers"][:2]) if row["shipment_numbers"] else "—"
        if len(row["shipment_numbers"]) > 2:
            row["shipments_preview"] = f"{row['shipments_preview']} та ще {len(row['shipment_numbers']) - 2}"

        if row["shortage_quantity"] > 0:
            row["status_label"] = "Дефіцит"
            row["status_kind"] = "empty"
            deficit_materials += 1
        elif row["demand_quantity"] > 0:
            row["status_label"] = "Покривається"
            row["status_kind"] = "ok"
        else:
            row["status_label"] = "Очікування"
            row["status_kind"] = "progress"

        total_demand = round(total_demand + row["demand_quantity"], 2)
        total_incoming = round(total_incoming + row["incoming_quantity"], 2)
        total_purchase_value = round(total_purchase_value + row["recommended_purchase_cost"], 2)
        rows.append(row)

    rows.sort(
        key=lambda row: (
            -row["shortage_quantity"],
            -row["demand_quantity"],
            row["material_name"],
        )
    )

    return {
        "rows": rows,
        "today": today,
        "horizon_end": horizon_end,
        "horizon_days": horizon_days,
        "issues": issues,
        "included_orders_count": included_orders_count,
        "included_shipments_count": included_shipments_count,
        "summary": {
            "deficit_materials": deficit_materials,
            "total_demand": total_demand,
            "total_incoming": total_incoming,
            "total_purchase_value": total_purchase_value,
        },
    }


def build_purchase_recommendations(material_forecast: dict[str, object]):
    rows = [
        row
        for row in material_forecast["rows"]
        if row["recommended_purchase_quantity"] > 0
    ]
    rows.sort(
        key=lambda row: (
            -row["recommended_purchase_cost"],
            -row["recommended_purchase_quantity"],
            row["material_name"],
        )
    )

    return {
        "rows": rows,
        "summary": {
            "materials_to_buy": len(rows),
            "total_purchase_quantity": round(
                sum(row["recommended_purchase_quantity"] for row in rows),
                2,
            ),
            "total_purchase_value": round(
                sum(row["recommended_purchase_cost"] for row in rows),
                2,
            ),
        },
    }


def build_sales_forecast(
    db,
    horizon_days: int,
    selected_product_id: int | None = None,
):
    today = date.today()
    period_start = today - timedelta(days=horizon_days - 1)
    history_start = datetime.combine(period_start, time.min)

    products = db.query(Product).order_by(Product.name.asc()).all()
    rows_by_product_id: dict[int, dict[str, object]] = {}

    for product in products:
        stock_packages = round(product.stock_packages or 0.0, 2)
        rows_by_product_id[product.id] = {
            "product_id": product.id,
            "product_code": product.product_code or "",
            "product_name": product.name or "",
            "unit_price": round(product.unit_price or 0.0, 2),
            "unit_price_label": format_money_label(product.unit_price),
            "stock_packages": stock_packages,
            "stock_packages_label": format_quantity_label(stock_packages),
            "sold_quantity": 0.0,
            "sold_quantity_label": "0",
            "sold_value": 0.0,
            "sold_value_label": format_money_label(0.0),
            "avg_daily_sales": 0.0,
            "avg_daily_sales_label": "0",
            "sales_count": 0,
            "last_sale_at": None,
            "last_sale_at_label": "—",
            "status_label": "Без продажів",
            "status_kind": "progress",
        }

    sale_movements = (
        db.query(ProductStockMovement)
        .filter(
            ProductStockMovement.movement_type == "sale",
            ProductStockMovement.created_at >= history_start,
        )
        .order_by(ProductStockMovement.created_at.asc(), ProductStockMovement.id.asc())
        .all()
    )

    daily_sales_by_product: dict[int, dict[date, dict[str, float]]] = {}

    for movement in sale_movements:
        row = rows_by_product_id.get(movement.product_id)
        if row is None:
            continue

        quantity = round(movement.quantity or 0.0, 2)
        total_value = round(
            movement.total_price if movement.total_price is not None else quantity * (movement.unit_price or 0.0),
            2,
        )

        row["sold_quantity"] = round(row["sold_quantity"] + quantity, 2)
        row["sold_value"] = round(row["sold_value"] + total_value, 2)
        row["sales_count"] += 1

        if movement.created_at and (
            row["last_sale_at"] is None or movement.created_at > row["last_sale_at"]
        ):
            row["last_sale_at"] = movement.created_at

        if movement.created_at is None:
            continue

        movement_day = movement.created_at.date()
        product_daily = daily_sales_by_product.setdefault(movement.product_id, {})
        day_bucket = product_daily.setdefault(
            movement_day,
            {"quantity": 0.0, "value": 0.0},
        )
        day_bucket["quantity"] = round(day_bucket["quantity"] + quantity, 2)
        day_bucket["value"] = round(day_bucket["value"] + total_value, 2)

    rows = []
    total_sold_quantity = 0.0
    total_sales_value = 0.0
    products_with_sales = 0

    for row in rows_by_product_id.values():
        row["avg_daily_sales"] = round(row["sold_quantity"] / horizon_days, 2) if horizon_days else 0.0
        row["avg_daily_sales_label"] = format_quantity_label(row["avg_daily_sales"])
        row["sold_quantity_label"] = format_quantity_label(row["sold_quantity"])
        row["sold_value_label"] = format_money_label(row["sold_value"])
        if row["last_sale_at"] is not None:
            row["last_sale_at_label"] = row["last_sale_at"].strftime("%d.%m.%Y %H:%M")

        if row["sold_quantity"] > 0:
            row["status_label"] = "Продається"
            row["status_kind"] = "ok"
            products_with_sales += 1
        elif row["stock_packages"] > 0:
            row["status_label"] = "Є залишок"
            row["status_kind"] = "progress"
        else:
            row["status_label"] = "Без руху"
            row["status_kind"] = "empty"

        total_sold_quantity = round(total_sold_quantity + row["sold_quantity"], 2)
        total_sales_value = round(total_sales_value + row["sold_value"], 2)
        rows.append(row)

    ranked_rows = sorted(
        rows,
        key=lambda row: (
            -row["sold_quantity"],
            -row["sold_value"],
            row["product_name"],
        ),
    )
    weakest_rows = sorted(
        rows,
        key=lambda row: (
            row["sold_quantity"],
            row["sold_value"],
            row["product_name"],
        ),
    )

    selected_row = None
    if selected_product_id is not None:
        selected_row = rows_by_product_id.get(selected_product_id)

    if selected_row is None and ranked_rows:
        selected_row = next(
            (row for row in ranked_rows if row["sold_quantity"] > 0),
            ranked_rows[0],
        )

    dynamics = []
    if selected_row is not None:
        product_daily_sales = daily_sales_by_product.get(selected_row["product_id"], {})
        max_daily_quantity = 0.0

        for offset in range(horizon_days):
            point_date = period_start + timedelta(days=offset)
            day_bucket = product_daily_sales.get(point_date, {"quantity": 0.0, "value": 0.0})
            quantity = round(day_bucket["quantity"], 2)
            value = round(day_bucket["value"], 2)
            max_daily_quantity = max(max_daily_quantity, quantity)
            dynamics.append(
                {
                    "date": point_date,
                    "date_label": point_date.strftime("%d.%m"),
                    "quantity": quantity,
                    "quantity_label": format_quantity_label(quantity),
                    "value": value,
                    "value_label": format_money_label(value),
                    "bar_width": 0,
                }
            )

        for point in dynamics:
            if max_daily_quantity <= 0 or point["quantity"] <= 0:
                point["bar_width"] = 0
            else:
                point["bar_width"] = max(8, round((point["quantity"] / max_daily_quantity) * 100))

    return {
        "rows": ranked_rows,
        "best_rows": [row for row in ranked_rows[:5]],
        "worst_rows": [row for row in weakest_rows[:5]],
        "selected_product": selected_row,
        "selected_product_id": (
            selected_row["product_id"]
            if selected_row is not None
            else None
        ),
        "product_options": [
            {
                "id": row["product_id"],
                "name": row["product_name"],
                "sold_quantity_label": row["sold_quantity_label"],
            }
            for row in ranked_rows
        ],
        "dynamics": dynamics,
        "period_start": period_start,
        "today": today,
        "summary": {
            "products_with_sales": products_with_sales,
            "products_without_sales": max(0, len(rows) - products_with_sales),
            "total_sold_quantity": total_sold_quantity,
            "total_sales_value": total_sales_value,
        },
    }


def dashboard_metrics(db) -> dict[str, float]:
    orders_total = (
        db.query(func.count(Order.id))
        .filter(Order.order_kind == "production")
        .filter(Order.closed_at.is_(None))
        .filter(Order.status != "Закрите")
        .scalar()
        or 0
    )
    pallets_total = (
        db.query(func.count(Pallet.id))
        .filter(func.coalesce(Pallet.remaining_quantity, Pallet.quantity) > 0)
        .scalar()
        or 0
    )
    materials_total = db.query(func.count(Material.id_nr)).scalar() or 0
    products_total = db.query(func.count(Product.id)).scalar() or 0
    materials_available = db.query(func.count(Material.id_nr)).filter(Material.stock > 0).scalar() or 0
    inventory_value = db.query(func.sum(Material.stock * Material.unit_price)).scalar() or 0.0

    return {
        "orders_total": orders_total,
        "pallets_total": pallets_total,
        "materials_total": materials_total,
        "products_total": products_total,
        "materials_available": materials_available,
        "inventory_value": round(inventory_value, 2),
    }


def render_template(request: Request, name: str, **context) -> HTMLResponse:
    base_context = {
        "request": request,
        "app_name": "Inventory Control",
        "message": context.pop("message", ""),
        "kind": context.pop("kind", "info"),
        "current_year": datetime.now().year,
    }
    base_context.update(context)
    return templates.TemplateResponse(request=request, name=name, context=base_context)


bootstrap_database()


@app.get("/", response_class=HTMLResponse)
async def home(request: Request, message: str = "", kind: str = "info"):
    with SessionLocal() as db:
        metrics = dashboard_metrics(db)
        forecast_snapshot = build_material_forecast_dataset(db, 14)
        recent_orders = (
            db.query(Order)
            .filter(Order.order_kind == "production")
            .order_by(Order.created_at.desc())
            .limit(5)
            .all()
        )
        low_stock = (
            db.query(Material)
            .order_by(Material.stock.asc(), Material.description.asc())
            .limit(5)
            .all()
        )

    menu_items = [
        {
            "title": "Замовлення",
            "subtitle": "Список і контроль поточних замовлень",
            "href": "/orders",
            "metric": metrics["orders_total"],
            "metric_label": "відкритих до виробництва",
        },
        {
            "title": "Склад",
            "subtitle": "Перевірка наявності та пошук палет за сировиною",
            "href": "/warehouse",
            "metric": metrics["pallets_total"],
            "metric_label": "палет у системі",
        },
        {
            "title": "Сировина",
            "subtitle": "Довідник матеріалів і ціна за одиницю",
            "href": "/materials",
            "metric": metrics["materials_total"],
            "metric_label": "позицій сировини",
        },
        {
            "title": "Товар",
            "subtitle": "Каталог товарів, ціна й собівартість за рецептом",
            "href": "/products",
            "metric": metrics["products_total"],
            "metric_label": "позицій товару",
        },
        {
            "title": "Продажі",
            "subtitle": "Залишок готового товару та продаж пакетів",
            "href": "/sales",
            "metric": metrics["products_total"],
            "metric_label": "товарів у продажу",
        },
        {
            "title": "Прогнозування",
            "subtitle": "Закупівлі сировини й продажі на горизонті",
            "href": "/forecasting",
            "metric": forecast_snapshot["summary"]["deficit_materials"],
            "metric_label": "позицій до закупівлі за 14 днів",
        },
    ]

    return render_template(
        request,
        "index.html",
        active_page="home",
        menu_items=menu_items,
        metrics=metrics,
        recent_orders=recent_orders,
        low_stock=low_stock,
        message=message,
        kind=kind,
    )


@app.get("/orders")
async def orders_root():
    return RedirectResponse(url="/orders/production", status_code=status.HTTP_303_SEE_OTHER)


@app.get("/sales", response_class=HTMLResponse)
async def sales_page(
    request: Request,
    open_sale: str = "",
    message: str = "",
    kind: str = "info",
):
    open_sale_product_id = parse_int_value(open_sale)

    with SessionLocal() as db:
        products = serialize_sales_products(db)

    return render_template(
        request,
        "sales.html",
        active_page="sales",
        products=products,
        open_sale_product_id=open_sale_product_id,
        message=message,
        kind=kind,
    )


@app.post("/sales")
async def create_sale(request: Request):
    data = await parse_form(request)

    with SessionLocal() as db:
        product_id = parse_int_value(data.get("product_id"))
        quantity = parse_float_value(data.get("quantity"), default=-1.0)

        if product_id is None:
            return redirect_with_message("/sales", "Товар для продажу не знайдено.", "error")

        redirect_target = f"/sales?open_sale={product_id}"
        product = db.get(Product, product_id)

        if product is None:
            return redirect_with_message("/sales", "Товар для продажу не знайдено.", "error")

        if quantity <= 0 or abs(quantity - round(quantity)) > 0.0001:
            return redirect_with_message(
                redirect_target,
                "Для продажу потрібно вказати цілу кількість пакетів.",
                "error",
            )

        quantity_packages = int(round(quantity))
        available_packages = round(product.stock_packages or 0.0, 2)
        if quantity_packages > available_packages:
            return redirect_with_message(
                redirect_target,
                f"Недостатньо товару в наявності. Доступно {format_quantity_label(available_packages)} пак.",
                "error",
            )

        product.stock_packages = round(available_packages - quantity_packages, 2)
        product_name = product.name or "Товар"
        sale_reference = f"SALE-{datetime.now().strftime('%Y%m%d%H%M%S')}-{product.id}"
        record_product_stock_movement(
            db,
            product=product,
            quantity=quantity_packages,
            movement_type="sale",
            reference_number=sale_reference,
            created_at=datetime.utcnow(),
        )
        db.commit()

    return redirect_with_message(
        "/sales",
        f"Продаж зафіксовано: {quantity_packages} пак. товару «{product_name}».",
        "success",
    )


@app.get("/forecasting", response_class=HTMLResponse)
async def forecasting_page(
    request: Request,
    mode: str = "purchases",
    horizon_days: str = "14",
    sales_product_id: str = "",
    message: str = "",
    kind: str = "info",
):
    selected_mode = normalize_forecast_mode(mode)
    selected_horizon = normalize_horizon_days(horizon_days)
    selected_sales_product_id = parse_int_value(sales_product_id)

    with SessionLocal() as db:
        material_forecast = build_material_forecast_dataset(db, selected_horizon)
        purchase_forecast = build_purchase_recommendations(material_forecast)
        sales_forecast = build_sales_forecast(db, selected_horizon, selected_sales_product_id)

    return render_template(
        request,
        "forecasting.html",
        active_page="forecasting",
        forecast_mode=selected_mode,
        forecasting_tabs=build_forecasting_submenu(
            selected_mode,
            selected_horizon,
            sales_forecast["selected_product_id"],
        ),
        horizon_options=[
            {
                "days": days,
                "active": days == selected_horizon,
                "href": build_forecasting_href(
                    selected_mode,
                    days,
                    sales_forecast["selected_product_id"],
                ),
            }
            for days in FORECAST_HORIZON_OPTIONS
        ],
        horizon_days=selected_horizon,
        material_forecast=material_forecast,
        purchase_forecast=purchase_forecast,
        sales_forecast=sales_forecast,
        message=message,
        kind=kind,
    )


@app.get("/orders/production", response_class=HTMLResponse)
async def production_orders_page(
    request: Request,
    sort: str = "due_date_asc",
    message: str = "",
    kind: str = "info",
):
    sort_mode = sort if sort in {"due_date_asc", "created_desc"} else "due_date_asc"

    with SessionLocal() as db:
        orders = serialize_orders(db, "production", include_closed=False, sort_mode=sort_mode)
        products_lookup = serialize_product_lookup(db)

    return render_template(
        request,
        "orders.html",
        active_page="orders",
        order_mode="production",
        order_submenu=build_order_submenu("production"),
        orders=orders,
        products_lookup=products_lookup,
        production_sort=sort_mode,
        message=message,
        kind=kind,
    )


@app.get("/orders/history", response_class=HTMLResponse)
async def production_orders_history_page(
    request: Request,
    history_type: str = "production",
    message: str = "",
    kind: str = "info",
):
    selected_history_type = history_type if history_type in {"production", "supply"} else "production"

    with SessionLocal() as db:
        history_orders = serialize_order_history(db) if selected_history_type == "production" else []
        history_shipments = serialize_supply_history(db) if selected_history_type == "supply" else []

    return render_template(
        request,
        "orders.html",
        active_page="orders",
        order_mode="history",
        order_submenu=build_order_submenu("history"),
        history_orders=history_orders,
        history_shipments=history_shipments,
        history_type=selected_history_type,
        message=message,
        kind=kind,
    )


@app.post("/orders/production")
async def create_production_order(request: Request):
    data = await parse_form(request)

    with SessionLocal() as db:
        sort_mode = data.get("sort") if data.get("sort") in {"due_date_asc", "created_desc"} else "due_date_asc"
        redirect_target = f"/orders/production?sort={quote(sort_mode)}"
        order_number = data.get("order_number") or next_order_number(db, "production")
        customer_name = data.get("partner_name", "")
        product_name = data.get("product_name", "")
        quantity = parse_float_value(data.get("quantity"), default=-1.0)
        due_date = parse_date_value(data.get("due_date", ""))

        if not customer_name or not product_name or quantity <= 0:
            return redirect_with_message(
                redirect_target,
                "Заповніть клієнта, продукт і коректну кількість замовлення.",
                "error",
            )

        product = resolve_product_by_name(db, product_name)
        if product is None:
            return redirect_with_message(
                redirect_target,
                "Оберіть продукт із каталогу товарів, щоб для замовлення можна було виконати списання.",
                "error",
            )

        db.add(
            Order(
                order_number=order_number,
                order_kind="production",
                customer_name=customer_name,
                product_name=product_name,
                product_id=product.id,
                quantity=quantity,
                unit_price=0.0,
                total_price=0.0,
                status=PRODUCTION_ORDER_STATUSES[0],
                due_date=due_date,
                notes="",
            )
        )

        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            return redirect_with_message(
                redirect_target,
                "Замовлення з таким номером уже існує. Вкажіть інший номер.",
                "error",
            )

    return redirect_with_message(
        redirect_target,
        "Замовлення до виробництва додано.",
        "success",
    )


@app.get("/orders/production/{order_id}", response_class=HTMLResponse)
async def production_order_detail_page(
    request: Request,
    order_id: int,
    produced_packages: str = "",
    message: str = "",
    kind: str = "info",
):
    with SessionLocal() as db:
        order = db.get(Order, order_id)
        if order is None or order.order_kind != "production":
            return redirect_with_message("/orders/production", "Замовлення не знайдено.", "error")
        writeoff_overrides, override_errors = parse_writeoff_overrides(dict(request.query_params))
        message_text = message
        message_kind = kind

        if override_errors and not message_text:
            message_text = override_errors[0]
            message_kind = "error"

        return render_production_order_detail_response(
            request,
            db,
            order,
            produced_packages_input=produced_packages,
            writeoff_overrides=writeoff_overrides,
            message=message_text,
            kind=message_kind,
        )


@app.post("/orders/production/{order_id}/close")
async def close_production_order(order_id: int, request: Request):
    data = await parse_form(request)

    with SessionLocal() as db:
        order = db.get(Order, order_id)
        if order is None or order.order_kind != "production":
            return redirect_with_message("/orders/production", "Замовлення не знайдено.", "error")

        if order.closed_at is not None:
            return redirect_to_production_order(
                order.id,
                order.produced_quantity,
                "Замовлення вже закрите.",
                "info",
            )

        produced_packages = parse_float_value(data.get("produced_packages"), default=-1.0)
        writeoff_overrides, override_errors = parse_writeoff_overrides(data)
        if override_errors:
            return render_production_order_detail_response(
                request,
                db,
                order,
                produced_packages_input=produced_packages,
                writeoff_overrides=writeoff_overrides,
                message=override_errors[0],
                kind="error",
            )

        plan = build_production_order_plan(db, order, produced_packages, writeoff_overrides)

        if plan["error"]:
            return render_production_order_detail_response(
                request,
                db,
                order,
                produced_packages_input=produced_packages,
                writeoff_overrides=writeoff_overrides,
                message=plan["error"],
                kind="error",
            )

        if plan["has_shortages"]:
            return render_production_order_detail_response(
                request,
                db,
                order,
                produced_packages_input=produced_packages,
                writeoff_overrides=writeoff_overrides,
                message="Недостатньо залишків по палетах для закриття замовлення.",
                kind="error",
            )

        if order.production_writeoffs:
            return redirect_to_production_order(
                order.id,
                produced_packages,
                "Для цього замовлення вже є історія списання.",
                "info",
            )

        now = datetime.utcnow()
        for line in plan["recipe_lines"]:
            for allocation in line["pallet_allocations"]:
                pallet = db.get(Pallet, allocation["pallet_id"])
                material = db.get(Material, line["material_id"]) if line["material_id"] is not None else None

                if pallet is None or material is None:
                    return render_production_order_detail_response(
                        request,
                        db,
                        order,
                        produced_packages_input=produced_packages,
                        writeoff_overrides=writeoff_overrides,
                        message="Під час списання не знайдено палету або матеріал.",
                        kind="error",
                    )

                current_available = pallet_available_quantity(pallet)
                if current_available < allocation["quantity"]:
                    return render_production_order_detail_response(
                        request,
                        db,
                        order,
                        produced_packages_input=produced_packages,
                        writeoff_overrides=writeoff_overrides,
                        message="Залишок по одній з палет уже змінився. Оновіть сторінку перед закриттям.",
                        kind="error",
                    )

        for line in plan["recipe_lines"]:
            for allocation in line["pallet_allocations"]:
                pallet = db.get(Pallet, allocation["pallet_id"])
                material = db.get(Material, line["material_id"]) if line["material_id"] is not None else None
                if pallet is None or material is None:
                    continue

                if not is_infinite_resource(material.id_nr):
                    current_available = pallet_available_quantity(pallet)
                    pallet.remaining_quantity = round(current_available - allocation["quantity"], 2)
                    material.stock = round(max(0.0, (material.stock or 0.0) - allocation["quantity"]), 2)

                db.add(
                    ProductionWriteoff(
                        order_id=order.id,
                        pallet_id=pallet.id,
                        material_id=material.id_nr,
                        material_name=material.description,
                        pallet_code=pallet.pallet_code or f"PAL-{pallet.id}",
                        quantity=allocation["quantity"],
                        created_at=now,
                    )
                )

        order.produced_quantity = round(produced_packages, 2)
        order.status = "Закрите"
        order.closed_at = now

        product = resolve_order_product(
            order,
            {item.id: item for item in db.query(Product).all()},
            {
                normalize_lookup_value(item.name or ""): item
                for item in db.query(Product).all()
            },
        )
        if product is not None and produced_packages > 0:
            product.stock_packages = round((product.stock_packages or 0.0) + produced_packages, 2)
            if order.product_id is None:
                order.product_id = product.id
            record_product_stock_movement(
                db,
                product=product,
                quantity=produced_packages,
                movement_type="production",
                order=order,
                reference_number=order.order_number,
                customer_name=order.customer_name or "",
                created_at=now,
            )

        db.commit()

    return redirect_to_production_order(
        order_id,
        produced_packages,
        f"Замовлення закрито, сировину списано, а на склад готової продукції оприбутковано {format_quantity_label(produced_packages)} пак.",
        "success",
    )


@app.get("/orders/supply", response_class=HTMLResponse)
async def supply_orders_page(request: Request, message: str = "", kind: str = "info"):
    with SessionLocal() as db:
        shipments = serialize_supply_shipments(db, include_stocked=False)
        materials_lookup = serialize_material_lookup(db)

    return render_template(
        request,
        "orders.html",
        active_page="orders",
        order_mode="supply",
        order_submenu=build_order_submenu("supply"),
        shipments=shipments,
        materials_lookup=materials_lookup,
        message=message,
        kind=kind,
    )


@app.post("/orders/supply")
async def create_supply_order(request: Request):
    data = await parse_form_lists(request)

    with SessionLocal() as db:
        shipment_number = (data.get("shipment_number", [""])[-1] if data.get("shipment_number") else "") or next_shipment_number(db)
        supplier_name = data.get("supplier_name", [""])[-1] if data.get("supplier_name") else ""
        arrival_date = parse_date_value(data.get("arrival_date", [""])[-1] if data.get("arrival_date") else "")
        arrival_time = parse_time_value(data.get("arrival_time", [""])[-1] if data.get("arrival_time") else "")

        if arrival_date is None or arrival_time is None:
            return redirect_with_message(
                "/orders/supply",
                "Для фури потрібно вказати дату і час прибуття.",
                "error",
            )

        material_ids = data.get("item_material_id", [])
        material_names = data.get("item_material_name", [])
        quantities = data.get("item_quantity", [])

        items_payload = []
        rows_count = max(len(material_ids), len(material_names), len(quantities))

        for index in range(rows_count):
            raw_material_id = material_ids[index] if index < len(material_ids) else ""
            raw_material_name = material_names[index] if index < len(material_names) else ""
            raw_quantity = quantities[index] if index < len(quantities) else ""

            if not raw_material_id and not raw_material_name and not raw_quantity:
                continue

            quantity = parse_float_value(raw_quantity, default=-1.0)
            material = resolve_material(db, parse_int_value(raw_material_id), raw_material_name)

            if material is None or quantity <= 0:
                return redirect_with_message(
                    "/orders/supply",
                    f"Перевірте позицію #{index + 1}: сировина має існувати, а кількість бути більшою за нуль.",
                    "error",
                )

            unit_price = round(material.unit_price or 0.0, 2)
            items_payload.append(
                SupplyShipmentItem(
                    material_id=material.id_nr,
                    material_name=material.description,
                    unit=material.unit or "",
                    quantity=quantity,
                    actual_quantity=None,
                    unit_price=unit_price,
                    total_price=round(quantity * unit_price, 2),
                    actual_total=0.0,
                    packages_count=1,
                )
            )

        if not items_payload:
            return redirect_with_message(
                "/orders/supply",
                "Додайте хоча б одну позицію сировини до фури.",
                "error",
            )

        shipment = SupplyShipment(
            shipment_number=shipment_number,
            supplier_name=supplier_name or None,
            arrival_date=arrival_date,
            arrival_time=arrival_time,
            status="planned",
            notes="",
        )
        shipment.items.extend(items_payload)
        recompute_shipment_totals(shipment)
        db.add(shipment)

        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            return redirect_with_message(
                "/orders/supply",
                "Фура з таким номером уже існує. Вкажіть інший номер.",
                "error",
            )

    return redirect_with_message(
        "/orders/supply",
        "Фуру із запланованою поставкою додано.",
        "success",
    )


@app.post("/orders/supply/{shipment_id}/arrive")
async def mark_shipment_arrived(shipment_id: int):
    with SessionLocal() as db:
        shipment = db.get(SupplyShipment, shipment_id)
        if shipment is None:
            return redirect_with_message("/orders/supply", "Фуру не знайдено.", "error")

        if shipment.status == "stocked":
            return redirect_with_message("/orders/supply", "Фура вже перенесена на склад.", "info")

        shipment.status = "receiving"
        db.commit()

    return redirect_with_message("/orders/supply", "Фура переведена в режим приймання.", "success")


@app.post("/orders/supply/{shipment_id}/review")
async def review_shipment(shipment_id: int, request: Request):
    data = await parse_form_lists(request)

    with SessionLocal() as db:
        shipment = db.get(SupplyShipment, shipment_id)
        if shipment is None:
            return redirect_with_message("/orders/supply", "Фуру не знайдено.", "error")

        if shipment.status == "stocked":
            return redirect_with_message("/orders/supply", "Фура вже перенесена на склад.", "info")

        line_ids = data.get("line_id", [])
        actual_quantities = data.get("actual_quantity", [])
        packages_counts = data.get("packages_count", [])

        lines_map = {item.id: item for item in shipment.items}
        now = datetime.utcnow()

        for index, raw_line_id in enumerate(line_ids):
            line_id = parse_int_value(raw_line_id)
            if line_id is None or line_id not in lines_map:
                return redirect_with_message("/orders/supply", "Не вдалося знайти позицію фури.", "error")

            item = lines_map[line_id]
            actual_quantity = parse_float_value(
                actual_quantities[index] if index < len(actual_quantities) else "",
                default=-1.0,
            )
            packages_count = parse_int_value(packages_counts[index] if index < len(packages_counts) else "") or 1

            if actual_quantity <= 0 or packages_count <= 0:
                return redirect_with_message(
                    "/orders/supply",
                    f"Перевірте позицію {item.material_name}: вага і кількість одиниць мають бути більшими за нуль.",
                    "error",
                )

            item.actual_quantity = round(actual_quantity, 2)
            item.actual_total = round(actual_quantity * (item.unit_price or 0.0), 2)
            item.packages_count = packages_count
            item.verified_at = now

        recompute_shipment_totals(shipment)
        db.commit()

    return redirect_with_message("/orders/supply", "Вагу по фурі збережено й перевірено.", "success")


@app.post("/orders/supply/{shipment_id}/stock")
async def move_shipment_to_stock(shipment_id: int):
    with SessionLocal() as db:
        shipment = db.get(SupplyShipment, shipment_id)
        if shipment is None:
            return redirect_with_message("/orders/supply", "Фуру не знайдено.", "error")

        if shipment.status == "stocked":
            return redirect_with_message("/orders/supply", "Фура вже перенесена на склад.", "info")

        if not shipment.items or any(item.verified_at is None for item in shipment.items):
            return redirect_with_message(
                "/orders/supply",
                "Спочатку потрібно перевірити всі позиції фури.",
                "error",
            )

        total_labels_needed = sum(item.packages_count or 1 for item in shipment.items)
        try:
            generated_labels = generate_pallet_labels(db, total_labels_needed)
        except ValueError as error:
            return redirect_with_message("/orders/supply", str(error), "error")

        received_at = datetime.utcnow()
        label_index = 0

        for item in shipment.items:
            actual_quantity = item.actual_quantity or 0.0
            packages_count = item.packages_count or 1
            quantities = split_quantity(actual_quantity, packages_count)

            material = db.get(Material, item.material_id)
            if material is None:
                return redirect_with_message(
                    "/orders/supply",
                    f"Не знайдено матеріал для позиції {item.material_name}.",
                    "error",
                )

            material.stock = round((material.stock or 0.0) + actual_quantity, 2)

            for quantity in quantities:
                db.add(
                    Pallet(
                        pallet_code=generated_labels[label_index],
                        material_id=item.material_id,
                        supply_shipment_id=shipment.id,
                        supply_shipment_item_id=item.id,
                        quantity=quantity,
                        remaining_quantity=quantity,
                        notes=f"Фура {shipment.shipment_number} · {item.material_name}",
                        received_at=received_at,
                    )
                )
                label_index += 1

        shipment.status = "stocked"
        shipment.stock_posted_at = received_at
        recompute_shipment_totals(shipment)
        db.commit()

    return redirect_with_message(
        "/orders/supply",
        "Товари переведені на склад, labels згенеровано.",
        "success",
    )


@app.get("/warehouse", response_class=HTMLResponse)
async def warehouse_page(
    request: Request,
    material_id: str = "",
    material_name: str = "",
    message: str = "",
    kind: str = "info",
):
    with SessionLocal() as db:
        materials_lookup = serialize_material_lookup(db)
        searched_material_id = parse_int_value(material_id)
        search_material_id = material_id.strip()
        search_material_name = material_name.strip()
        search_result = None
        search_error = ""
        all_pallets = serialize_all_pallets(db)

        if search_material_id or search_material_name:
            material = resolve_material(db, searched_material_id, search_material_name)

            if material is None:
                search_error = "Сировину не знайдено. Введіть точний IdNr або оберіть найменування зі списку."
            else:
                search_result = serialize_pallet_search_results(db, material)
                search_material_id = str(material.id_nr)
                search_material_name = material.description or ""

    return render_template(
        request,
        "warehouse.html",
        active_page="warehouse",
        materials_lookup=materials_lookup,
        search_material_id=search_material_id,
        search_material_name=search_material_name,
        search_result=search_result,
        search_error=search_error,
        all_pallets=all_pallets,
        message=message,
        kind=kind,
    )


@app.post("/warehouse/pallets")
async def add_pallet(request: Request):
    data = await parse_form(request)

    with SessionLocal() as db:
        material_id = parse_int_value(data.get("material_id"))
        description = data.get("description", "")
        unit = data.get("unit", "")
        quantity = parse_float_value(data.get("quantity"), default=-1.0)
        pallet_code = data.get("pallet_code", "") or None
        notes = data.get("notes", "")

        if quantity <= 0:
            return redirect_with_message(
                "/warehouse",
                "Кількість на палеті має бути більшою за нуль.",
                "error",
            )

        if material_id is None:
            material_id = next_material_id(db)

        material = db.get(Material, material_id)
        if material is None:
            if not description:
                return redirect_with_message(
                    "/warehouse",
                    "Для нової палети вкажіть назву матеріалу.",
                    "error",
                )

            material = Material(
                id_nr=material_id,
                description=description,
                unit=unit,
                stock=0.0,
                unit_price=0.0,
            )
            db.add(material)
        else:
            if description:
                material.description = description
            if unit:
                material.unit = unit

        material.stock = round((material.stock or 0.0) + quantity, 2)

        db.add(
            Pallet(
                pallet_code=pallet_code,
                material_id=material.id_nr,
                quantity=quantity,
                remaining_quantity=quantity,
                notes=notes,
            )
        )

        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            return redirect_with_message(
                "/warehouse",
                "Палета з таким кодом уже є. Використайте інший код.",
                "error",
            )

    return redirect_with_message("/warehouse", "Палету успішно додано на склад.", "success")


@app.get("/materials", response_class=HTMLResponse)
async def materials_page(request: Request, message: str = "", kind: str = "info"):
    with SessionLocal() as db:
        materials = serialize_materials(db)

    return render_template(
        request,
        "materials.html",
        active_page="materials",
        materials=materials,
        message=message,
        kind=kind,
    )


@app.post("/materials")
async def save_material(request: Request):
    data = await parse_form(request)

    with SessionLocal() as db:
        material_id = parse_int_value(data.get("material_id"))
        description = data.get("description", "")
        unit = data.get("unit", "")
        unit_price = parse_float_value(data.get("unit_price"), default=-1.0)

        material = db.get(Material, material_id) if material_id is not None else None
        if material is not None and not description:
            description = material.description

        if not description or unit_price < 0:
            return redirect_with_message(
                "/materials",
                "Вкажіть назву сировини і коректну ціну за одиницю.",
                "error",
            )

        if material_id is None:
            material_id = next_material_id(db)

        if material is None:
            material = Material(
                id_nr=material_id,
                description=description,
                unit=unit,
                stock=0.0,
                unit_price=unit_price,
            )
            db.add(material)
        else:
            material.description = description
            material.unit = unit
            material.unit_price = unit_price

        db.commit()

    success_message = "Сировину оновлено." if data.get("material_id") else "Сировину збережено."
    return redirect_with_message("/materials", success_message, "success")


@app.get("/products", response_class=HTMLResponse)
async def products_page(
    request: Request,
    message: str = "",
    kind: str = "info",
    open_product: str = "",
):
    with SessionLocal() as db:
        products = serialize_products(db)
        materials_lookup = serialize_material_lookup(db)
        open_product_id = parse_int_value(open_product)

    return render_template(
        request,
        "products.html",
        active_page="products",
        products=products,
        materials_lookup=materials_lookup,
        open_product_id=open_product_id,
        message=message,
        kind=kind,
    )


@app.post("/products")
async def save_product(request: Request):
    data = await parse_form(request)

    with SessionLocal() as db:
        product_id = parse_int_value(data.get("product_id"))
        unit_price = parse_float_value(data.get("unit_price"), default=-1.0)

        if product_id is None or unit_price < 0:
            return redirect_with_message(
                "/products",
                "Вкажіть коректну ціну за одиницю товару.",
                "error",
            )

        product = db.get(Product, product_id)
        if product is None:
            return redirect_with_message("/products", "Товар не знайдено.", "error")

        product.unit_price = round(unit_price, 2)
        db.commit()

    return redirect_to_product(product.id, "Ціну товару оновлено.", "success")


@app.post("/products/{product_id}/recipe")
async def save_product_recipe(product_id: int, request: Request):
    data = await parse_form_lists(request)

    with SessionLocal() as db:
        product = db.get(Product, product_id)
        if product is None:
            return redirect_with_message("/products", "Товар не знайдено.", "error")

        recipe_total_weight_values = data.get("recipe_total_weight", [])
        recipe_total_weight = parse_float_value(
            recipe_total_weight_values[-1] if recipe_total_weight_values else "",
            default=-1.0,
        )
        if recipe_total_weight <= 0:
            return redirect_to_product(
                product.id,
                "Вкажіть коректну загальну вагу партії для рецепта.",
                "error",
            )

        material_ids = data.get("item_material_id", [])
        ingredient_names = data.get("item_ingredient_name", [])
        quantities = data.get("item_quantity", [])
        notes = data.get("item_note", [])

        recipe_items: list[ProductRecipeItem] = []
        rows_count = max(len(material_ids), len(ingredient_names), len(quantities), len(notes))

        for index in range(rows_count):
            raw_material_id = material_ids[index] if index < len(material_ids) else ""
            raw_ingredient_name = ingredient_names[index] if index < len(ingredient_names) else ""
            raw_quantity = quantities[index] if index < len(quantities) else ""
            raw_note = notes[index] if index < len(notes) else ""

            if not raw_material_id and not raw_ingredient_name and not raw_quantity and not raw_note:
                continue

            quantity = parse_float_value(raw_quantity, default=-1.0)
            material = resolve_material(db, parse_int_value(raw_material_id), raw_ingredient_name)
            ingredient_name = (
                material.description
                if material is not None
                else raw_ingredient_name.strip()
            )

            if quantity <= 0:
                return redirect_to_product(
                    product.id,
                    f"Перевірте рядок рецепта #{index + 1}: кількість має бути більшою за нуль.",
                    "error",
                )

            if not ingredient_name:
                return redirect_to_product(
                    product.id,
                    f"Перевірте рядок рецепта #{index + 1}: вкажіть інгредієнт або коректний IdNr.",
                    "error",
                )

            recipe_items.append(
                ProductRecipeItem(
                    material_id=material.id_nr if material is not None else None,
                    ingredient_name=ingredient_name,
                    quantity=round(quantity, 2),
                    unit="кг/тонну",
                    note=raw_note.strip(),
                    position=len(recipe_items) + 1,
                )
            )

        if not recipe_items:
            return redirect_to_product(
                product.id,
                "У рецепті має бути хоча б один інгредієнт.",
                "error",
            )

        product.recipe_total_weight = round(recipe_total_weight, 2)
        product.recipe_items.clear()
        for item in recipe_items:
            product.recipe_items.append(item)

        db.commit()

    return redirect_to_product(product.id, "Рецепт товару оновлено.", "success")
