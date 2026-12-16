#!/bin/bash
cd ~/christmas-tree
if [ -f app.pid ] && kill -0 $(cat app.pid) 2>/dev/null; then
  echo already-running
else
  PORT=29928 nohup python3 app.py > app.log 2>&1 &
  echo $! > app.pid
fi
sleep 1
curl -fs http://127.0.0.1:29928/health && echo && echo christmas-tree up
