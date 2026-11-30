import csv, json, math, time
import statistics as st
from pathlib import Path
import requests

# URLs fournies par l'organisateur (inscription sous l'id "paul_transon")
MARKET_URL = "https://raw.githubusercontent.com/exofri/ensim-trade-center/refs/heads/main/docs/data/market.json"
HOLDINGS_URL = "https://raw.githubusercontent.com/exofri/ensim-trade-center/refs/heads/main/traders/paul_transon/holdings.json"

TRADERS_URL = "https://raw.githubusercontent.com/exofri/ensim-trade-center/refs/heads/main/traders"
BASELINES = ["random_trader", "random_buyer", "random_seller"]  # seuls autres portefeuilles lus (décision confidentialité)
HISTORY_CSV = Path("data/history.csv")

MIN_MONEY_RESERVE = 50 # never let a buy signal spend below this much money

# Stratégies possibles par produit, réglages choisis par backtest (voir DECISIONS.md) :
#   ("zscore", n)              : retour à la moyenne, moyenne/écart-type sur n ticks
#   ("momentum", n)            : suivi de tendance, moyenne sur n ticks + sa pente
#   ("cycle", h, log, fenêtre) : modèle tendance + cycle ajusté sur le passé, signal = variation
#                                prévue à h ticks / écart-type du modèle (log : ajusté sur log(prix))
#   ("hold",)                  : garder, aucun ordre (= « ne rien faire »)
#   ("sell",)                  : tout vendre, 100 unités par tick (le maximum) jusqu'à zéro — encaissement manuel
COMMON = {"hold": ("hold",), "sell": ("sell",)}
OPTIONS = {
    "A": {"zscore": ("zscore", 48), "momentum": ("momentum", 10), "cycle": ("cycle", 15, False, None), **COMMON},
    "B": {"zscore": ("zscore", 20), "momentum": ("momentum", 10), "cycle": ("cycle", 15, False, None), **COMMON},
    "C": {"zscore": ("zscore", 20), "momentum": ("momentum", 10), "cycle": ("cycle", 15, True, 150), **COMMON},
}
DEFAULT_CHOICE = {"A": "zscore", "B": "cycle", "C": "zscore"}
CONFIG_FILE = Path("config/strategies.json")   # choix modifiable via l'action GitHub « Changer de stratégie »
MOMENTUM_SLOPE_LAG = 5          # pente = moyenne actuelle vs moyenne d'il y a 5 ticks


def load_strategies():
    """Stratégie choisie pour chaque produit : config/strategies.json, sinon valeurs par défaut.
    Un nom inconnu est ignoré (on garde le défaut) plutôt que de faire planter le bot."""
    choice = dict(DEFAULT_CHOICE)
    if CONFIG_FILE.exists():
        with open(CONFIG_FILE, encoding="utf-8-sig") as f:   # -sig : tolère un BOM (fichier édité sous Windows)
            for p, name in json.load(f).items():
                if p in OPTIONS and name in OPTIONS[p]:
                    choice[p] = name
    return {p: OPTIONS[p][choice[p]] for p in OPTIONS}


STRATEGIES = load_strategies()
BUY_PRIORITY = ["A", "C", "B"]  # répartition de l'argent entre achats (règle c, backtest portefeuille)

def fetch_json(url):
    resp = requests.get(url, proxies={"http": None, "https": None}, timeout=(10, 20))
    resp.raise_for_status()
    return resp.json()

# --- Les deux indicateurs ----------------------------------------------------
def zscore(prices, window):
    """À combien d'écarts-types de sa moyenne (sur `window` ticks) est le dernier prix ?
    None si pas assez d'historique ou prix parfaitement plat."""
    if len(prices) < window:
        return None
    recent = prices[-window:]
    std = st.pstdev(recent)
    if std == 0:
        return None
    return (prices[-1] - st.mean(recent)) / std

def momentum(prices, window, lag=MOMENTUM_SLOPE_LAG):
    """Renvoie (prix au-dessus de la moyenne ?, moyenne en hausse ?), ou None si historique court."""
    if len(prices) < window + lag:
        return None
    ma_now = st.mean(prices[-window:])
    ma_before = st.mean(prices[-window - lag:-lag])
    return prices[-1] > ma_now, ma_now > ma_before

def _solve(M, v):
    """Résout M·x = v (élimination de Gauss avec pivot), pour le petit système 4×4."""
    n = len(v)
    A = [row[:] + [v[i]] for i, row in enumerate(M)]
    for c in range(n):
        p = max(range(c, n), key=lambda r: abs(A[r][c]))
        A[c], A[p] = A[p], A[c]
        for r in range(c + 1, n):
            f = A[r][c] / A[c][c]
            for k in range(c, n + 1):
                A[r][k] -= f * A[c][k]
    x = [0.0] * n
    for r in range(n - 1, -1, -1):
        x[r] = (A[r][n] - sum(A[r][k] * x[k] for k in range(r + 1, n))) / A[r][r]
    return x


def fit_cycle(prices, log=False, window=None):
    """Ajuste prix(t) = a + b·t + c·sin(2πt/T) + d·cos(2πt/T) sur le PASSÉ (moindres carrés),
    T cherché de 10 à 160 ticks. Renvoie (f, écart-type de l'erreur, T, transformation inverse)."""
    ys = [math.log(x) for x in prices] if log else list(prices)
    ts = list(range(len(prices)))
    if window:
        ys, ts = ys[-window:], ts[-window:]
    best = None
    for T in range(10, 161):
        w = 2 * math.pi / T
        X = [(1.0, t, math.sin(w * t), math.cos(w * t)) for t in ts]
        M = [[sum(r[i] * r[j] for r in X) for j in range(4)] for i in range(4)]
        v = [sum(r[i] * y for r, y in zip(X, ys)) for i in range(4)]
        c = _solve(M, v)
        f = (lambda c, w: lambda t: c[0] + c[1] * t + c[2] * math.sin(w * t) + c[3] * math.cos(w * t))(c, w)
        sse = sum((f(t) - y) ** 2 for t, y in zip(ts, ys))
        if best is None or sse < best[0]:
            best = (sse, f, T)
    sse, f, T = best
    return f, math.sqrt(sse / len(ys)), T, (math.exp if log else (lambda y: y))


_fits = {}   # cache : le signal et la phrase du journal réutilisent le même ajustement


def cycle_forecast(prices, h, log, window):
    """(variation prévue / écart-type, prix modèle maintenant, prix prévu dans h ticks, période T)."""
    key = (len(prices), prices[-1], log, window)
    if key not in _fits:
        _fits[key] = fit_cycle(prices, log, window)
    f, sd, T, back = _fits[key]
    now = len(prices) - 1
    ratio = (f(now + h) - f(now)) / sd if sd > 0 else 0.0
    return ratio, back(f(now)), back(f(now + h)), T

# --- Le signal (la fonction demandée par le sujet) ----------------------------
def compute_signal(prices, strategy):
    """
    prices   : historique d'UN produit (du plus ancien au plus récent)
    strategy : ("zscore", n), ("momentum", n), ("cycle", h, log, fenêtre), ("hold",) ou ("sell",)
    Renvoie un float dans [-1, 1] : positif = achat, négatif = vente, 0 = rien.
    """
    kind, window = strategy[0], (strategy[1] if len(strategy) > 1 else None)
    if kind == "hold":
        return 0.0
    if kind == "sell":
        return -1.0                           # vente maximale ; limitée aux unités détenues dans main()
    if kind == "zscore":                      # retour à la moyenne
        z = zscore(prices, window)
        if z is None:
            return 0.0
        return max(-1.0, min(1.0, -z / 2))    # bas -> achat, haut -> vente, gradué
    if kind == "momentum":                    # suivi de tendance
        m = momentum(prices, window)
        if m is None:
            return 0.0
        above, rising = m
        if above and rising:
            return 1.0                        # tendance haussière confirmée
        if not above and not rising:
            return -1.0                       # tendance baissière confirmée
        return 0.0                            # signaux contradictoires : on attend
    if kind == "cycle":                       # anticipe le cycle (modèle ajusté sur le passé seul)
        h, log, win = strategy[1:]
        if len(prices) < 100:                 # trop court pour trouver un cycle fiable
            return 0.0
        ratio = cycle_forecast(prices, h, log, win)[0]
        return max(-1.0, min(1.0, ratio))     # hausse prévue -> achat, baisse -> vente, gradué
    raise ValueError(f"stratégie inconnue : {kind}")

# --- Répartition de l'argent entre les achats --------------------------------
def apply_budget_guard(raw_signal, money, price, reserve=MIN_MONEY_RESERVE):
    # A buy signal (positive) that would spend into the reserve gets scaled down,
    # not silently zeroed out -- you still act on the signal, just smaller. A sell
    # signal is never touched here: selling only ever adds money, never risks it.
    if raw_signal <= 0:
        return raw_signal
    if money <= reserve:
        return 0.0
    max_affordable_units = (money - reserve) / price
    desired_units = 100 * raw_signal
    if desired_units <= max_affordable_units:
        return raw_signal
    return round(max_affordable_units / 100, 3)

def allocate(raw, money, prices_now):
    """Règle c : on sert les achats dans l'ordre BUY_PRIORITY ; chacun ne voit que
    l'argent LAISSÉ par les précédents (le garde du prof appliqué en cascade)."""
    final, money_left = {}, money
    for p in BUY_PRIORITY:
        final[p] = apply_budget_guard(raw[p], money_left, prices_now[p])
        if final[p] > 0:
            money_left -= 100 * final[p] * prices_now[p]
    return final

# --- Journal ------------------------------------------------------------------
def make_reason(p, prices, raw, final):
    """Phrase d'une ligne pour le journal de décisions."""
    kind, window = STRATEGIES[p][0], (STRATEGIES[p][1] if len(STRATEGIES[p]) > 1 else None)
    units = f"{abs(100 * final):.1f}".removesuffix(".0")   # 1.4 reste 1.4 (avant : arrondi à 1)
    if final > 0:
        # comparé au brut ARRONDI : 0.15 vs 0.1501 n'est pas une réduction (bug 27/11)
        action = f"achat {units}" + (" (réduit : argent)" if final < round(raw, 3) else "")
    elif final < 0:
        action = f"vente {units}"
    else:
        action = "rien (pas d'argent)" if raw > 0 else "rien"
    if kind == "hold":
        return f"{p} garder (ne rien faire) → rien"
    if kind == "sell":
        return f"{p} encaissement : tout vendre, 100 max par tick → {action if final < 0 else 'rien (plus d unités)'}"
    if kind == "zscore":
        z = zscore(prices, window)
        if z is None:
            return f"{p} : historique insuffisant, rien"
        position = "sous" if z < 0 else "au-dessus de"
        return f"{p} {position} sa moyenne {window} (z={z:+.2f}) → {action}"
    if kind == "cycle":
        if len(prices) < 100:
            return f"{p} : historique insuffisant, rien"
        ratio, now, later, T = cycle_forecast(prices, *STRATEGIES[p][1:])
        return (f"{p} cycle {T} ticks : prévision {now:.3f} → {later:.3f} dans {window} ticks "
                f"({ratio:+.2f} σ) → {action}")
    m = momentum(prices, window)
    if m is None:
        return f"{p} : historique insuffisant, rien"
    above, rising = m
    return (f"{p} {'au-dessus de' if above else 'sous'} sa moyenne {window}, "
            f"moyenne {'en hausse' if rising else 'en baisse'} → {action}")

def portfolio_value(holdings, last_prices):
    return holdings["money"] + sum(q * last_prices[p] for p, q in holdings["products"].items())

def log_history(row):
    """1 ligne par tick dans data/history.csv. Si le tick est déjà enregistré, la ligne
    est REMPLACÉE : elle garde la DERNIÈRE décision calculée, celle que le marché lira
    au tick suivant (incident 27/11 : la 1re version gardait un calcul périmé)."""
    HISTORY_CSV.parent.mkdir(exist_ok=True)
    rows = []
    if HISTORY_CSV.exists():
        with open(HISTORY_CSV, encoding="utf-8", newline="") as f:
            rows = list(csv.DictReader(f))
    row = {k: str(v) for k, v in row.items()}
    if rows and rows[-1]["tick"] == row["tick"]:
        rows[-1] = row
        print(f"Tick {row['tick']} déjà enregistré : ligne mise à jour (dernière décision)")
    else:
        rows.append(row)
        print(f"Ajouté au journal : tick {row['tick']}")
    with open(HISTORY_CSV, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(row.keys()))
        writer.writeheader()
        writer.writerows(rows)

def main():
    market = fetch_json(MARKET_URL)
    holdings = fetch_json(HOLDINGS_URL)
    products = market["products"]
    history = market["history"]

    series = {p: [row[p] for row in history] for p in products}
    prices_now = {p: series[p][-1] for p in products}
    raw = {p: compute_signal(series[p], STRATEGIES[p]) for p in products}
    final = allocate(raw, holdings["money"], prices_now)
    # Sécurité : jamais de vente au-delà des unités détenues (pas de vente à découvert ;
    # comportement du marché inconnu dans ce cas, donc on ne lui demande jamais)
    for p in products:
        final[p] = max(final[p], -math.floor(holdings["products"][p] * 10) / 1000)

    decision = {p: round(final[p], 3) for p in products}
    decision["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with open("decision.json", "w", encoding="utf-8") as f:
        json.dump(decision, f, indent=2)
    print(f"Wrote decision.json: {decision}")

    # --- Historique pour le dashboard : 1 ligne par tick (colonnes inchangées) --
    last = history[-1]
    row = {"tick": last["t"], "tick_time": last["timestamp"], "run_time": decision["updated_at"]}
    for p in products:
        row[f"price_{p}"] = last[p]
    for p in products:
        z = zscore(series[p], STRATEGIES[p][1]) if STRATEGIES[p][0] == "zscore" else None
        row[f"z_{p}"] = "" if z is None else round(z, 3)   # vide si la stratégie n'est pas le z-score
        row[f"signal_{p}"] = decision[p]
    row["money"] = round(holdings["money"], 2)
    for p in products:
        row[f"units_{p}"] = round(holdings["products"][p], 2)
    row["value"] = round(portfolio_value(holdings, last), 2)
    for b in BASELINES:
        row[f"value_{b}"] = round(portfolio_value(fetch_json(f"{TRADERS_URL}/{b}/holdings.json"), last), 2)
    row["reason"] = " | ".join(make_reason(p, series[p], raw[p], decision[p]) for p in products)
    log_history(row)

if __name__ == "__main__":
    main()
