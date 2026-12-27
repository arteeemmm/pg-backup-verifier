-- Recreate demo schema so repeated runs produce identical totals.
DROP TABLE IF EXISTS order_items;
DROP TABLE IF EXISTS orders;

CREATE TABLE orders (
    id integer PRIMARY KEY,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE order_items (
    id integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    order_id integer NOT NULL REFERENCES orders (id) ON DELETE CASCADE,
    product_name text NOT NULL,
    unit_price numeric(10, 2) NOT NULL CHECK (unit_price > 0),
    quantity integer NOT NULL CHECK (quantity > 0)
);

INSERT INTO orders (id)
SELECT gs
FROM generate_series(1, 100) AS gs;

-- Two deterministic items per order: easy to verify expected sums by hand.
INSERT INTO order_items (order_id, product_name, unit_price, quantity)
SELECT
    gs,
    'Товар A-' || lpad(gs::text, 3, '0'),
    (100 + gs * 10)::numeric(10, 2),
    1 + (gs % 3)
FROM generate_series(1, 100) AS gs
UNION ALL
SELECT
    gs,
    'Товар B-' || lpad(gs::text, 3, '0'),
    (50 + gs * 5)::numeric(10, 2),
    2
FROM generate_series(1, 100) AS gs
ORDER BY 1, 2;
