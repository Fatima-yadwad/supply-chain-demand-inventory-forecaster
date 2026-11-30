-- Additive compatibility changes for the established Supabase schema.
-- Kaggle has no inventory, order quantity, price, discount, weather,
-- competitor pricing, seasonality, or epidemic measurements.
alter table if exists public.sales_history
  alter column inventory_level drop not null;
alter table if exists public.sales_history
  alter column units_ordered drop not null;
alter table if exists public.sales_history
  alter column price drop not null;
alter table if exists public.sales_history
  alter column discount drop not null;
alter table if exists public.sales_history
  alter column weather_condition drop not null;
alter table if exists public.sales_history
  alter column competitor_pricing drop not null;
alter table if exists public.sales_history
  alter column seasonality drop not null;
alter table if exists public.sales_history
  alter column epidemic drop not null;
alter table if exists public.sales_history
  alter column demand type numeric using demand::numeric;
alter table if exists public.sales_history
  alter column units_sold type numeric using units_sold::numeric;

-- A dataset-scoped unique key already protects imports. Remove only the
-- legacy global key, which otherwise blocks the same sales record in a
-- second dataset despite its distinct dataset_id.
alter table if exists public.sales_history
  drop constraint if exists unique_sales_record;
