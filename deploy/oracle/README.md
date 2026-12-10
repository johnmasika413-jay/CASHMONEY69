# Deploying CashMoney on Oracle Cloud Always Free ($0/month)

## 1. Create Your Oracle Cloud VM
1. Sign up at [Oracle Cloud Free Tier](https://www.oracle.com/cloud/free/) (requires a non-prepaid card for verification; Always Free resources have **$0** monthly cost).
2. Go to **Compute -> Instances -> Create Instance**:
   - **Image:** `Ubuntu 24.04` (or `Ubuntu 22.04`).
   - **Shape:** Pick **Ampere `VM.Standard.A1.Flex`** (`2 OCPUs`, `12 GB RAM`) if available in your home region, or **`VM.Standard.E2.1.Micro`** (`1 GB RAM`, the setup script automatically adds 2 GB swap).
   - **SSH Key:** Download the private key (`.key`) or paste your Mac's `~/.ssh/id_ed25519.pub`.
3. Open HTTP traffic in Oracle's firewall:
   - Click your instance -> **Subnet** -> **Default Security List** -> **Add Ingress Rules**:
     - Source CIDR: `0.0.0.0/0`
     - IP Protocol: `TCP`
     - Destination Port Range: `80,443`

## 2. Copy Your Project & `.env` to the VM
From your Mac Terminal (replace `<PUBLIC_IP>` and `<KEY_PATH>`):

```bash
ssh -i <KEY_PATH> ubuntu@<PUBLIC_IP> "mkdir -p ~/Vibe-Trading"
rsync -avz --exclude node_modules --exclude venv --exclude .venv --exclude .vibe-dev \
  -e "ssh -i <KEY_PATH>" ~/Vibe-Trading/ ubuntu@<PUBLIC_IP>:~/Vibe-Trading/
```

## 3. Run the One-Command Setup on the VM
```bash
ssh -i <KEY_PATH> ubuntu@<PUBLIC_IP>
cd ~/Vibe-Trading
bash deploy/oracle/setup-oracle.sh
```

## 4. Verify
- Open `http://<PUBLIC_IP>` in Safari or your phone.
- Click **Test Telegram** to confirm `@Cashmoney369bot` responds.
- Click **START LIVE** so the 24/7 scanner stays active even when your Mac is closed.

### Useful Commands on the VM
- Check backend logs: `sudo journalctl -u cashmoney-backend -f`
- Restart backend: `sudo systemctl restart cashmoney-backend`
