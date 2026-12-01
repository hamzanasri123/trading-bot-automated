# analysis/performance_analyzer.py
"""
Performance report generator from the SQLite trading journal.
"""
import os
import sqlite3

import pandas as pd


def analyze_performance(db_path: str = "logs/trading_journal.db") -> None:
    print("--- Rapport de Performance du Bot d'Arbitrage ---")

    if not os.path.exists(db_path):
        print(f"Erreur: La base de données '{db_path}' est introuvable.")
        return

    try:
        with sqlite3.connect(db_path) as conn:
            df = pd.read_sql_query("SELECT * FROM trades", conn)
    except Exception as e:
        print(f"Erreur lors de la lecture de la base de données: {e}")
        return

    if df.empty:
        print("Aucun trade enregistré pour le moment.")
        return

    df["profit_usd"] = pd.to_numeric(df["profit_usd"], errors="coerce").fillna(0.0)
    executed = df[df["status"].isin(["FILLED", "HEDGED_ORPHAN"])] if "status" in df.columns else df

    total_events = len(df)
    total_executed = len(executed)
    profitable = executed[executed["profit_usd"] > 0]
    losing = executed[executed["profit_usd"] <= 0]

    total_profit_usd = executed["profit_usd"].sum()
    win_rate = (len(profitable) / total_executed) * 100.0 if total_executed > 0 else 0.0
    avg_profit = total_profit_usd / total_executed if total_executed > 0 else 0.0
    total_gains = profitable["profit_usd"].sum()
    total_losses = abs(losing["profit_usd"].sum())
    profit_factor = total_gains / total_losses if total_losses > 0 else float("inf")

    print("\n--- Résumé Général ---")
    print(f"Événements enregistrés:     {total_events}")
    print(f"Trades exécutés:            {total_executed}")
    print(f"PnL Net Total:              ${total_profit_usd:+.4f}")
    print(f"Win Rate:                   {win_rate:.2f}%")
    print(f"Profit Factor:              {profit_factor:.2f}")
    print(f"Gain moyen / trade exécuté: ${avg_profit:+.4f}")

    if not executed.empty and "symbol" in executed.columns:
        print("\n--- Performance par Paire ---")
        by_symbol = executed.groupby("symbol").agg(
            trades=("profit_usd", "count"),
            net_pnl_usd=("profit_usd", "sum"),
            avg_pnl_usd=("profit_usd", "mean"),
        )
        print(by_symbol.to_string())

    print("\n--- 5 Derniers Événements ---")
    cols = [c for c in ["timestamp", "event_type", "symbol", "status", "volume", "profit_usd"] if c in df.columns]
    print(df[cols].tail(5).to_string(index=False))


if __name__ == "__main__":
    analyze_performance()
