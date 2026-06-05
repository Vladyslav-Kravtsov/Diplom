from datetime import datetime

from sqlalchemy import Column, Date, DateTime, Float, ForeignKey, Integer, String, Text, Time
from sqlalchemy.orm import relationship

from app.database import Base

class Material(Base):
    __tablename__ = "materials"

    id_nr = Column(Integer, primary_key=True, index=True)
    description = Column(String)
    unit = Column(String)
    stock = Column(Float, default=0.0)
    unit_price = Column(Float, default=0.0)

    pallets = relationship("Pallet", back_populates="material")
    product_recipe_items = relationship("ProductRecipeItem", back_populates="material")


class Product(Base):
    __tablename__ = "products"

    id = Column(Integer, primary_key=True, index=True)
    product_code = Column(Integer, unique=True, nullable=False, index=True)
    name = Column(String, nullable=False)
    unit_price = Column(Float, nullable=False, default=0.0)
    pack_weight_grams = Column(Float, nullable=True)
    recipe_total_weight = Column(Float, nullable=False, default=1000.0)
    stock_packages = Column(Float, nullable=False, default=0.0)

    recipe_items = relationship(
        "ProductRecipeItem",
        back_populates="product",
        cascade="all, delete-orphan",
        order_by="ProductRecipeItem.position",
    )
    orders = relationship("Order", back_populates="product")
    stock_movements = relationship(
        "ProductStockMovement",
        back_populates="product",
        cascade="all, delete-orphan",
        order_by="ProductStockMovement.id",
    )


class ProductRecipeItem(Base):
    __tablename__ = "product_recipe_items"

    id = Column(Integer, primary_key=True, index=True)
    product_id = Column(Integer, ForeignKey("products.id"), nullable=False, index=True)
    material_id = Column(Integer, ForeignKey("materials.id_nr"), nullable=True, index=True)
    ingredient_name = Column(String, nullable=False)
    quantity = Column(Float, nullable=False, default=0.0)
    unit = Column(String, nullable=False, default="кг/тонну")
    note = Column(Text, default="")
    position = Column(Integer, nullable=False, default=0)

    product = relationship("Product", back_populates="recipe_items")
    material = relationship("Material", back_populates="product_recipe_items")


class Pallet(Base):
    __tablename__ = "pallets"

    id = Column(Integer, primary_key=True, index=True)
    pallet_code = Column(String, unique=True, nullable=True)
    material_id = Column(Integer, ForeignKey("materials.id_nr"), nullable=False, index=True)
    supply_shipment_id = Column(Integer, ForeignKey("supply_shipments.id"), nullable=True, index=True)
    supply_shipment_item_id = Column(Integer, ForeignKey("supply_shipment_items.id"), nullable=True, index=True)
    quantity = Column(Float, nullable=False, default=0.0)
    remaining_quantity = Column(Float, nullable=True)
    notes = Column(Text, default="")
    received_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    material = relationship("Material", back_populates="pallets")
    supply_shipment = relationship("SupplyShipment", back_populates="pallets")
    supply_shipment_item = relationship("SupplyShipmentItem", back_populates="pallets")
    production_writeoffs = relationship("ProductionWriteoff", back_populates="pallet")


class Order(Base):
    __tablename__ = "orders"

    id = Column(Integer, primary_key=True, index=True)
    order_number = Column(String, unique=True, nullable=False, index=True)
    order_kind = Column(String, nullable=False, default="production")
    customer_name = Column(String, nullable=False)
    product_name = Column(String, nullable=False)
    product_id = Column(Integer, ForeignKey("products.id"), nullable=True, index=True)
    material_id = Column(Integer, ForeignKey("materials.id_nr"), nullable=True, index=True)
    quantity = Column(Float, nullable=False, default=0.0)
    produced_quantity = Column(Float, nullable=True)
    unit_price = Column(Float, nullable=False, default=0.0)
    total_price = Column(Float, nullable=False, default=0.0)
    status = Column(String, nullable=False, default="Нове")
    due_date = Column(Date, nullable=True)
    notes = Column(Text, default="")
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    closed_at = Column(DateTime, nullable=True)

    material = relationship("Material")
    product = relationship("Product", back_populates="orders")
    production_writeoffs = relationship(
        "ProductionWriteoff",
        back_populates="order",
        cascade="all, delete-orphan",
        order_by="ProductionWriteoff.id",
    )


class ProductionWriteoff(Base):
    __tablename__ = "production_writeoffs"

    id = Column(Integer, primary_key=True, index=True)
    order_id = Column(Integer, ForeignKey("orders.id"), nullable=False, index=True)
    pallet_id = Column(Integer, ForeignKey("pallets.id"), nullable=True, index=True)
    material_id = Column(Integer, ForeignKey("materials.id_nr"), nullable=False, index=True)
    material_name = Column(String, nullable=False)
    pallet_code = Column(String, nullable=False)
    quantity = Column(Float, nullable=False, default=0.0)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    order = relationship("Order", back_populates="production_writeoffs")
    pallet = relationship("Pallet", back_populates="production_writeoffs")
    material = relationship("Material")


class ProductStockMovement(Base):
    __tablename__ = "product_stock_movements"

    id = Column(Integer, primary_key=True, index=True)
    product_id = Column(Integer, ForeignKey("products.id"), nullable=False, index=True)
    order_id = Column(Integer, ForeignKey("orders.id"), nullable=True, index=True)
    movement_type = Column(String, nullable=False, default="production")
    quantity = Column(Float, nullable=False, default=0.0)
    unit_price = Column(Float, nullable=False, default=0.0)
    total_price = Column(Float, nullable=False, default=0.0)
    reference_number = Column(String, nullable=False, default="")
    customer_name = Column(String, nullable=False, default="")
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    product = relationship("Product", back_populates="stock_movements")
    order = relationship("Order")


class SupplyShipment(Base):
    __tablename__ = "supply_shipments"

    id = Column(Integer, primary_key=True, index=True)
    shipment_number = Column(String, unique=True, nullable=False, index=True)
    supplier_name = Column(String, nullable=True)
    arrival_date = Column(Date, nullable=False)
    arrival_time = Column(Time, nullable=False)
    status = Column(String, nullable=False, default="planned")
    planned_total = Column(Float, nullable=False, default=0.0)
    actual_total = Column(Float, nullable=False, default=0.0)
    notes = Column(Text, default="")
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    stock_posted_at = Column(DateTime, nullable=True)

    items = relationship(
        "SupplyShipmentItem",
        back_populates="shipment",
        cascade="all, delete-orphan",
        order_by="SupplyShipmentItem.id",
    )
    pallets = relationship("Pallet", back_populates="supply_shipment")


class SupplyShipmentItem(Base):
    __tablename__ = "supply_shipment_items"

    id = Column(Integer, primary_key=True, index=True)
    shipment_id = Column(Integer, ForeignKey("supply_shipments.id"), nullable=False, index=True)
    material_id = Column(Integer, ForeignKey("materials.id_nr"), nullable=False, index=True)
    material_name = Column(String, nullable=False)
    unit = Column(String, default="")
    quantity = Column(Float, nullable=False, default=0.0)
    actual_quantity = Column(Float, nullable=True)
    unit_price = Column(Float, nullable=False, default=0.0)
    total_price = Column(Float, nullable=False, default=0.0)
    actual_total = Column(Float, nullable=False, default=0.0)
    packages_count = Column(Integer, nullable=False, default=1)
    verified_at = Column(DateTime, nullable=True)

    shipment = relationship("SupplyShipment", back_populates="items")
    material = relationship("Material")
    pallets = relationship("Pallet", back_populates="supply_shipment_item")
