#!/bin/bash
cd "$(dirname "$0")"
K="-i $HOME/.ssh/hostinger_vps_ed25519 -o BatchMode=yes -o ConnectTimeout=20"
{ echo "== $(date)"; scp $K contab_20261209.tgz base.md5 base_home.md5 base_resp.md5 remoto.sh root@187.124.42.68:/root/ && ssh $K root@187.124.42.68 'bash /root/remoto.sh'; echo "rc=$?"; } > publicar.out 2>&1
