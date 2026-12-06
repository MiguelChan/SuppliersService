CREATE TABLE suppliersdb.ledger_suppliers (
    supplier_id uuid PRIMARY KEY,
    issuer varchar(512) NOT NULL,
    subject varchar(255) NOT NULL,
    ledger_id varchar(255) NOT NULL,
    request_id varchar(255) NOT NULL,
    display_name varchar(255) NOT NULL,
    UNIQUE (issuer, subject, ledger_id, request_id)
);
