# wedge-classifier ütemezés-regisztráció

A layer-3 wedge-detektor (scripts/wedge-classifier.py) 3 percenkénti,
determinisztikus (LLM-mentes) futtatásához. Geordi governance-korlát miatt nem
regisztrálhatja; ezt a parancsot Picard vagy Arnold futtassa a marveen gyökérből:

```bash
curl -s -X POST http://localhost:3420/api/schedules \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer $(cat store/.dashboard-token)" \
  -d '{
    "name": "wedge-classifier",
    "description": "Layer-3 wedge detektor: tmux pane-osztalyozo (IDLE/BUSY/WEDGED/STUCK/PERMISSION/SESSION-LIMIT), session-limit auto-felold, nulla LLM-token.",
    "schedule": "*/3 * * * *",
    "agent": "picard",
    "type": "command",
    "command": "python3 /Users/gruzmanarnold/marveen/scripts/wedge-classifier.py --resolve >> /Users/gruzmanarnold/marveen/store/wedge-classifier.log 2>&1",
    "timeoutMs": 30000,
    "failThreshold": 3
  }'
```

Megjegyzések:
- `type=command`: a schedule runner közvetlenül futtatja, NEM megy LLM-session felé.
- `--resolve`: a session-limit modalt az 1-es opcióval ("Stop and wait") oldja
  fel, SOHA nem upgrade-el.
- Riasztás (WEDGED/STUCK/PERMISSION): scripts/notify.sh, 30 perc cooldown
  session+állapot páronként.
- Log: store/wedge-classifier.log; állapot: store/wedge-classifier-state.json.
- Leállítás: a task kikapcsolása a dashboard Ütemezések oldalán.
