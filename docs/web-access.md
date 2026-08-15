# karpathy web access

## Şu an (local-only, güvenli default)

systemd user unit: `karpathy-serve.service`

```bash
systemctl --user status karpathy-serve     # state
systemctl --user restart karpathy-serve    # restart
journalctl --user -u karpathy-serve -f    # live log
```

Lenovo'da browser → `http://127.0.0.1:8090` → TUI (4 tab: Inbox / Goals / Chat / Telemetry).

`textual_serve` Starlette tabanlı WebSocket server, port 8090, bind 127.0.0.1.

## Telefondan erişim — 2 yol

### Yol A: SSH tunnel (en güvenli, en hızlı)

Telefon Lenovo'ya SSH erişimi varsa:

```bash
# Telefon / başka makineden:
ssh -L 8090:127.0.0.1:8090 user@<lenovo-ip>
# Sonra phone browser → http://localhost:8090
```

Tunneling kapanırsa erişim kapanır, kaldırma kolay. Ek auth katmanı yok ama SSH zaten authenticated.

### Yol B: Cloudflare Tunnel + Access (kalıcı public URL, auth gerekir)

Cloudflared tunnel zaten var (`<tunnel-id>`). Ek ingress:

1. `~/.cloudflared/config.yml` dosyasına ekle (chat-bridge'in altına):

   ```yaml
     - hostname: agent.example.com
       service: http://127.0.0.1:8090
       originRequest:
         connectTimeout: 5s
         noTLSVerify: false
   ```

2. DNS:

   ```bash
   cloudflared tunnel route dns <tunnel-id> agent.example.com
   ```

3. Cloudflared'ı restart (systemd unit veya process yöneticin).

4. **KRİTİK: Cloudflare Access policy ekle** — Zero Trust dashboard'dan:
   - Applications → Add → Self-hosted
   - Domain: `agent.example.com`
   - Policy: email `<operator-email>` (One-time PIN auth)
   - Session duration: 24h veya 30 gün

   **Bu adım atlanırsa karpathy URL'i public olur**: bilen herkes TUI chat'inden komut çalıştırabilir, memory okuyabilir, council pahalı çağrılar tetikleyebilir. **YAPMA atlanmaz.**

## Auth neden gerekli

karpathy TUI'sinde Chat sekmesi sistemin council brain'ine bağlı. Auth'sız maruz kalırsa:
- arbitrary prompt injection → memory leak, kişisel veri sızıntısı
- yeni packet'ler spawn edilebilir
- pahalı LLM çağrıları → cost cap'i bypass etmenin yolu yok ama daily cap aşımına kadar yakar
- aktif goal'lerin durumu değiştirilebilir

CF Access bunları toptan engeller.

## v0.6 (current) auth state

karpathy serve'in kendi auth katmanı yok. Tüm güvenlik ya SSH (Yol A) ya da CF Access (Yol B) üzerinden gelir. Built-in basic auth gelecek versiyonlarda planlı.
