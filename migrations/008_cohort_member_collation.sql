-- CohortStore orders (value, member) both in Python (code point order) and in SQL. RDS databases
-- default to a linguistic collation (en_US), which orders 'E-2' after 'E1' and 'b' before 'C',
-- so the stored median cursor could drift. Byte order matches Python. Rebuilds the primary key
-- and cohort_value_order; run publish-runtime afterwards to recompute every cursor.
ALTER TABLE runtime.cohort_value ALTER COLUMN member TYPE text COLLATE "C";
