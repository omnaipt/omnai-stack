@echo off
cd /d "%~dp0"
"C:\Program Files\Git\bin\bash.exe" -c "scp -i ~/.ssh/hostinger_vps_ed25519 ligar_portao.py root@187.124.42.68:/root/ && ssh -t -i ~/.ssh/hostinger_vps_ed25519 root@187.124.42.68 python3 /root/ligar_portao.py"
pause
