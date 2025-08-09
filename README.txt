INFUTURE VPN Bot (payments + polling)

Files:
- main.py : bot code. Creates orders, builds CryptoPay/Tinkoff payments, polls status and issues product when paid.
- .env    : contains tokens (already filled for testing). Replace with your own secure values for production.
- data/standard : .conf files (5 included).
- data/premium.txt : premium VLESS keys.
- requirements.txt, runtime.txt, Procfile, README.txt

How it works:
1) User selects tariff -> bot creates order (status pending).
2) User chooses payment provider -> bot creates invoice and sends payment URL.
3) Bot polls provider status every POLL_INTERVAL seconds for up to POLL_TIMEOUT seconds.
4) When provider reports paid -> bot issues file/key (one-time) and marks order done.

Testing:
- Use /simpay <order_id> as admin to simulate payment and test issuance.

Security:
- Tokens kept in .env for demo; on Replit/Railway prefer using environment secrets, not .env in repo.
