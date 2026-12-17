SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS products(
    id                       INTEGER PRIMARY KEY AUTOINCREMENT,
    name                     TEXT NOT NULL UNIQUE COLLATE NOCASE,
    unit                     TEXT NOT NULL,
    default_shelf_life_hours REAL NOT NULL DEFAULT 72 CHECK(default_shelf_life_hours > 0),
    min_stock                REAL NOT NULL DEFAULT 0  CHECK(min_stock >= 0),
    pack_size                REAL NOT NULL DEFAULT 1  CHECK(pack_size > 0)
);

CREATE TABLE IF NOT EXISTS dishes(
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    name   TEXT NOT NULL UNIQUE COLLATE NOCASE,
    price  REAL NOT NULL DEFAULT 0 CHECK(price >= 0),
    active INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS dish_ingredients(
    dish_id    INTEGER NOT NULL REFERENCES dishes(id),
    product_id INTEGER NOT NULL REFERENCES products(id),
    quantity   REAL NOT NULL CHECK(quantity > 0),
    PRIMARY KEY(dish_id, product_id)
);

CREATE TABLE IF NOT EXISTS deliveries(
    id         TEXT PRIMARY KEY,
    number     TEXT NOT NULL UNIQUE,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS batches(
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    delivery_id      TEXT NOT NULL REFERENCES deliveries(id),
    product_id       INTEGER NOT NULL REFERENCES products(id),
    quantity_initial REAL NOT NULL CHECK(quantity_initial > 0),
    quantity         REAL NOT NULL CHECK(quantity >= 0),
    shelf_life_hours REAL NOT NULL CHECK(shelf_life_hours > 0),
    received_at      REAL NOT NULL,
    expires_at       REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_batches_fefo ON batches(product_id, expires_at, id);

CREATE TABLE IF NOT EXISTS orders(
    id         TEXT PRIMARY KEY,
    created_at REAL NOT NULL,
    total      REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS order_items(
    order_id TEXT    NOT NULL REFERENCES orders(id),
    dish_id  INTEGER NOT NULL REFERENCES dishes(id),
    quantity INTEGER NOT NULL CHECK(quantity > 0),
    PRIMARY KEY(order_id, dish_id)
);

CREATE TABLE IF NOT EXISTS writeoffs(
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id   INTEGER NOT NULL REFERENCES batches(id),
    product_id INTEGER NOT NULL REFERENCES products(id),
    quantity   REAL NOT NULL CHECK(quantity > 0),
    reason     TEXT NOT NULL CHECK(reason IN ('order', 'expired')),
    order_id   TEXT,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_writeoffs_time ON writeoffs(reason, created_at);

CREATE TABLE IF NOT EXISTS shortages(
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    rejection_id TEXT NOT NULL,
    product_id   INTEGER NOT NULL REFERENCES products(id),
    missing      REAL NOT NULL,
    created_at   REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS events(
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at REAL NOT NULL,
    kind       TEXT NOT NULL,
    message    TEXT NOT NULL
);
"""
