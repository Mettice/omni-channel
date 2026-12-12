-- Invented demo data for the fictional fmcg company, the same as retell/tools/demo_data.json.
-- Run after 005. Safe to re-run: it puts these rows back as they were, and touches no others.
-- Not for a real company.

insert into shipments (reference, mode, route, status, last_event, eta) values
  ('SHP-48213', 'sea',  'Rotterdam to Lagos',   'at sea',          'Departed Rotterdam on 2026-12-02', '2026-12-28'),
  ('SHP-51907', 'land', 'Hamburg to Lyon',      'delivered',       'Delivered and signed for on 2026-12-04', null),
  ('SHP-60022', 'sea',  'Rotterdam to Mombasa', 'awaiting vessel', 'Container loaded at the warehouse on 2026-12-08', '2027-01-19'),
  ('SHP-61450', 'sea',  'Rotterdam to Tema',    'delayed',         'Held at transhipment port (Algeciras) since 2026-12-06; new vessel being booked', '2027-01-05')
on conflict (reference) do update set
  mode = excluded.mode, route = excluded.route, status = excluded.status,
  last_event = excluded.last_event, eta = excluded.eta, updated_at = now();

insert into products (code, name) values
  ('OIL-SF-1L',      'Refined sunflower oil, 1 litre'),
  ('OIL-SF-5L',      'Refined sunflower oil, 5 litres'),
  ('OIL-RS-5L',      'Rapeseed oil, 5 litres'),
  ('OIL-PO-20L',     'Palm olein, 20 litres'),
  ('GRN-RICE-5',     'Long-grain parboiled rice, 5 kg'),
  ('GRN-RICE-25',    'Long-grain parboiled rice, 25 kg'),
  ('HH-LP-500G',     'Laundry powder, 500 g'),
  ('HH-LP-2KG',      'Laundry powder, 2 kg'),
  ('HH-LP-15KG',     'Laundry powder, 15 kg'),
  ('HH-DS-750',      'Liquid dish soap, 750 ml'),
  ('HH-MC-1L',       'Multi-surface cleaner, 1 litre'),
  ('BEV-MALT-330',   'Malt drink, 330 ml'),
  ('BEV-JUICE-330',  'Tropical juice drink, 330 ml'),
  ('BEV-WATER-1500', 'Bottled water, 1.5 litres')
on conflict (code) do update set name = excluded.name, active = true;
