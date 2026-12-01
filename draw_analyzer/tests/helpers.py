"""Shared test data: order exports for every game and an independent pure-Python reference."""
import csv
import io
import random

import numpy as np

from app.engine import CHANCE, RUMBLE, STRAIGHT
from app.games import get_game

HEADER = ["Sl.No", "POS No.", "Order ID", "Product Name", "Store Name", "Seller Name", "Seller Mobile", "Bind With",
          "Straight Amount", "Rumble Amount", "Chance Amount", "Payment Status", "Purchase Date", "Coupons"]
PRODUCT = {"fun5": "FUN 5", "lucky3": "LUCKY 3", "4ball": "4 BALL", "xtreme6": "XTREME 6", "power7": "POWER 7"}


def random_line(game, r):
    if game.family == "digit":
        return [r.randrange(10) for _ in range(game.size)]
    return r.sample(range(1, game.pool_max + 1), game.size)


def make_rows(name, n=800, seed=1, product=None):
    g, r = get_game(name), random.Random(seed)
    rows = []
    for i in range(n):
        nums = random_line(g, r)
        if g.family == "digit":
            s, ru, c = r.random() < .5, r.random() < .4, r.random() < .5
            if not (s or ru or c):
                c = True
        else:
            s, ru, c = False, False, True
        rows.append([i + 1, 1000 + i % 37, f"ORD{i:06d}", product or PRODUCT[name], f"Store {i % 11}",
                     f"Seller {i % 13}", f"5{i:08d}", "", 5 * s, 5 * ru, 5 * c, "Success", "30/11/2026 10:00",
                     ",".join(map(str, nums))])
    return rows


def csv_bytes(rows, header=HEADER):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    w.writerows(rows)
    return buf.getvalue().encode()


def xlsx_bytes(rows, header=HEADER):
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.append(header)
    for row in rows:
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def reference_tiers(game, line, flags, draw):
    """Which tiers one line wins for one draw - written from the game rules, not from the engine."""
    won = set()
    if game.family == "digit":
        if flags & STRAIGHT and list(line) == list(draw):
            won.add("straight")
        if flags & RUMBLE and sorted(line) == sorted(draw):
            won.add("rumble")
        if flags & CHANCE:
            for m in range(game.size, 0, -1):
                if list(line[-m:]) == list(draw[-m:]):
                    won.add(f"chance_{m}")
                    break
    else:
        k = len(set(line) & set(draw))
        if k >= game.min_match:
            won.add(str(k))
    return won


def reference_counts(game, lines, flags, draw):
    c = dict.fromkeys(game.tiers, 0)
    for line, f in zip(lines, flags):
        for t in reference_tiers(game, line, f, draw):
            c[t] += 1
    return np.array([c[t] for t in game.tiers])


def lines_of(name, rows):
    """(numbers as written, flags) of export rows"""
    g = get_game(name)
    out, fl = [], []
    for row in rows:
        out.append([int(x) for x in str(row[13]).split(",")])
        fl.append((STRAIGHT if row[8] else 0) | (RUMBLE if row[9] else 0) | (CHANCE if row[10] else 0)
                  if g.family == "digit" else CHANCE)
    return out, fl
