#!/bin/sh
# OH2P boot hook for HomeCortex native PCM client
(
    sleep 12
    /data/homecortex/start-agent.sh start >/tmp/homecortex-boot.log 2>&1
) &
