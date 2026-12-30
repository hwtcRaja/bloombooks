"""
One-time import: four finished Mainstage shows from their budget spreadsheets,
so forecasting and Budget Approval have real history to compare against.

  Singin' in the Rain   2021-2022   (Singin_in_the_Rain_Budget.xlsx)
  Bye Bye Birdie        2022-2023   (Bye_Bye_Birdie_Spring_2023_Budget.xlsx)
  Cinderella            2023-2024   (Cindy_Budget___Ads.xlsx; tickets from Raja)
  Rock of Ages          2024-2025   (ROA_-_Budget___Ads_1.xlsx)

Each show is created as category MS, status closed, board-approved and
locked, with:
  - its budgeted total as the total budget
  - License and Venue rental lines (budget = estimate, spent = actual)
  - one department per other spreadsheet line (budget and actual spent)
  - revenue lines for tickets, concessions, program ads, merchandise

Safe to run more than once: a show that already exists with the same name
and season is skipped.

HOW TO RUN THIS ONCE
---------------------
On Railway, from your project directory with the Railway CLI installed:

    railway run python import_historical_mainstages.py

Or locally, with your production DATABASE_URL exported first:

    export DATABASE_URL="postgres://...."   # copy from Railway's Variables tab
    python3 import_historical_mainstages.py
"""
import os
import sys
import psycopg2
import psycopg2.extras

# (name, budget, actual) — budget is what the sheet planned, actual is spent.
SHOWS = [
    {
        'name': "Singin' in the Rain", 'season': '2021-2022', 'first_performance_date': '2022-05-20',
        'total_budget': 23545.00,
        'license': (3735.00, 3735.00),          # Royalties (incl. rent, materials, security fee)
        'venue': (12510.00, 14333.15),          # Theater Rental (incl. $1,173.20 overage fee)
        'departments': [
            ('Set Rental', 500.00, 265.00),
            ('Costumes / Props', 3000.00, 3000.00),
            ('Advertising', 750.00, 20.00),
            ('Programs', 1500.00, 1130.00),
            ('Lights / Tech', 500.00, 0.00),
            ('Rehearsal Space', 800.00, 800.00),
            ('Concessions', 250.00, 240.00),
        ],
        'revenue': [
            ('Ticket Sales', 'Four performances, May 20-22, 2022', 0, 9660.00),
            ('Concessions', 'Cash $671 + card $363', 0, 1034.00),
            ('Program Ads', None, 0, 162.50),
        ],
        'note': 'Imported from the Singin in the Rain budget spreadsheet. 4 shows; $25 adult / $20 child.',
    },
    {
        'name': 'Bye Bye Birdie', 'season': '2022-2023', 'first_performance_date': None,
        'total_budget': 24239.49,
        'license': (3246.60, 3246.60),
        'venue': (15250.89, 13730.84),          # Performance Space
        'departments': [
            ('Rehearsal Space', 600.00, 600.00),
            ('Costumes', 900.00, 727.07),
            ('Rehearsal Tracks', 303.00, 303.00),
            ('Scenery / Props', 1467.00, 2069.64),
            ('U-Haul Rental', 105.00, 312.49),
            ('Concessions', 250.00, 323.23),
            ('Materials', 400.00, 400.00),
            ('Music', 1717.00, 1717.00),
        ],
        'revenue': [
            ('Ticket Sales', 'Final as of 6/11/2023', 16000.00, 14681.50),
            ('Concessions', 'Final as of 6/11/2023', 1000.00, 1189.00),
            ('Program Ads', None, 1000.00, 25.00),
            ('Merchandise', 'Threadless', 0, 49.61),
            ('Other', 'Baby Birdies enrollment', 1990.00, 796.00),
        ],
        'note': 'Imported from the Bye Bye Birdie Spring 2023 budget spreadsheet.',
    },
    {
        'name': 'Cinderella', 'season': '2023-2024', 'first_performance_date': None,
        'total_budget': 25000.00,
        'license': (4667.13, 4667.13),          # covers, tracks, scripts
        'venue': (13821.77, 13821.77),          # Performance Space $11,770.27 + added fees $2,051.50
        'departments': [
            ('Scenery / Props', 2000.00, 1669.76),
            ('U-Haul Rental', 300.00, 219.00),
            ('Costumes', 2000.00, 4127.74),
            ('New Projector (one-time)', 4698.31, 4698.31),
        ],
        'revenue': [
            ('Ticket Sales', None, 0, 18049.80),
            ('Program Ads', None, 0, 650.00),
        ],
        'note': 'Imported from the Cinderella budget spreadsheet. Concessions revenue not on record. '
                'Includes a one-time $4,698.31 projector purchase.',
    },
    {
        'name': 'Rock of Ages', 'season': '2024-2025', 'first_performance_date': None,
        'total_budget': 38000.00,
        'license': (6843.67, 6843.67),
        'venue': (19517.40, 19517.40),          # Performance Space
        'departments': [
            ('Rehearsal Space', 1200.00, 1200.00),   # donated space / in-kind sponsor
            ('Rehearsal Tracks', 55.00, 55.00),
            ('Scenery / Props', 6000.00, 5371.10),
            ('U-Haul Rental', 300.00, 136.24),
            ('Costumes', 2105.00, 1578.03),
            ('Advertising', 200.00, 250.00),
            ('Lighting (A/V)', 1000.00, 999.75),
            ('Concessions', 350.00, 359.51),
            ('Programs', 700.00, 745.00),
            ('Patches for Band', 350.00, 350.00),
        ],
        'revenue': [
            ('Ticket Sales', 'As of 5/4/2025', 25000.00, 16359.38),
            ('Concessions', None, 1200.00, 1891.00),
            ('Program Ads', None, 650.00, 595.00),
            ('Merchandise', 'Fan packs', 250.00, 360.00),
        ],
        'note': 'Imported from the Rock of Ages budget spreadsheet. $21,920.63 of the budget was donated '
                '(Kimmie Sue $6,000 + matching gifts $6,000 + space grant $9,920.63); donations are contributed '
                'income and are not counted as show revenue. $25 student / $28 adult.',
    },
]


def main():
    url = os.environ.get('DATABASE_URL')
    if not url:
        sys.exit('DATABASE_URL is not set.')
    conn = psycopg2.connect(url)
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        for s in SHOWS:
            cur.execute('SELECT id FROM bb_productions WHERE name=%s AND season=%s', (s['name'], s['season']))
            if cur.fetchone():
                print(f"skip   {s['name']} ({s['season']}) - already there")
                continue
            lic_b, lic_a = s['license']
            ven_b, ven_a = s['venue']
            hard_total = round(lic_b + ven_b, 2)
            est_tickets = next((r[2] for r in s['revenue'] if r[0] == 'Ticket Sales'), 0) or 0
            est_conc = next((r[2] for r in s['revenue'] if r[0] == 'Concessions'), 0) or 0
            cur.execute('''INSERT INTO bb_productions
                    (name, season, description, total_budget, status, category,
                     license_cost, venue_rate, studio_charge, hard_costs_total, hard_costs_locked,
                     board_approved, board_approved_at, budget_approval_status,
                     est_ticket_sales, est_concessions, first_performance_date)
                VALUES (%s,%s,%s,%s,'closed','MS', %s,%s,0,%s,1, 1,%s,'approved', %s,%s,%s) RETURNING id''',
                (s['name'], s['season'], s['note'], s['total_budget'],
                 lic_b, ven_b, hard_total, s['season'][-4:] + '-06-30',
                 est_tickets, est_conc, s['first_performance_date']))
            pid = cur.fetchone()['id']
            for kind, label, (b, a) in (('license', 'License', s['license']), ('venue', 'Venue rental', s['venue'])):
                cur.execute('''INSERT INTO bb_budgets (name, area, season, total_amount, spent, production_id, hard_cost_kind)
                               VALUES (%s,'Hard costs',%s,%s,%s,%s,%s)''', (label, s['season'], b, a, pid, kind))
            for name, b, a in s['departments']:
                cur.execute('''INSERT INTO bb_budgets (name, area, season, total_amount, spent, production_id)
                               VALUES (%s,%s,%s,%s,%s,%s)''', (name, name, s['season'], b, a, pid))
            for source, desc, expected, actual in s['revenue']:
                cur.execute('''INSERT INTO bb_production_revenue (production_id, source, description, expected, actual)
                               VALUES (%s,%s,%s,%s,%s)''', (pid, source, desc, expected or actual, actual))
            spent = round(lic_a + ven_a + sum(d[2] for d in s['departments']), 2)
            rev = round(sum(r[3] for r in s['revenue']), 2)
            print(f"added  {s['name']} ({s['season']}) - budget ${s['total_budget']:,.2f}, "
                  f"spent ${spent:,.2f}, revenue ${rev:,.2f}")
        conn.commit()
        print('Done.')
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


if __name__ == '__main__':
    main()
