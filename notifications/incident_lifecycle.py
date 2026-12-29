"""Durable owner notification lifecycle; no collector or listing writes."""
from datetime import timedelta

def reconcile(store, problems, observed_active, recoverable, now, daytime, send, url, namespace="incidents"):
    """Retry unconfirmed deliveries after a cooldown; recover only on verified checks."""
    incidents = store.data.setdefault(namespace, {})
    for key, explanation in problems.items():
        entry = incidents.get(key, {})
        if not entry.get("active"):
            # Preserve a queued recovery until it has been sent.
            pending = entry.get("recovery_pending")
            entry = {"active": True, "first_at": now.isoformat()}
            if pending:
                entry["recovery_pending"] = pending
            incidents[key] = entry
        entry.update(text=explanation, run_url=url)
    for key, entry in incidents.items():
        if entry.get("active") and key not in observed_active and key in recoverable:
            entry["active"] = False
            entry["recovered_at"] = now.isoformat()
            if entry.get("receipt"):
                entry["recovery_pending"] = {"text": entry.get("text", key)}
    store.save()
    if not daytime(now):
        return
    from datetime import datetime
    errors = []
    def deliver(entry, prefix, message):
        if entry.get(prefix+"receipt"):
            return True
        stamp = entry.get(prefix+"claimed_at")
        if stamp:
            try:
                if now-datetime.fromisoformat(stamp) < timedelta(minutes=30):
                    return False
            except (ValueError, TypeError):
                pass
        entry[prefix+"claimed_at"] = now.isoformat()
        store.save()
        try:
            receipt = send(message)
            if not receipt or not receipt.get("message_id"):
                raise RuntimeError("Missing delivery receipt")
        except Exception:
            errors.append("Unconfirmed technical delivery")
            return False
        entry[prefix+"receipt"] = receipt
        store.save()
        return True
    for key, entry in incidents.items():
        pending = entry.get("recovery_pending")
        if pending and not entry.get("active"):
            if deliver(pending, "", "✅ Работа восстановлена\nКонтрольная проверка подтвердила устранение ранее выявленной проблемы.\nПредыдущая проблема (устранена): "+pending["text"]+"\nЖурнал: "+url):
                entry.pop("recovery_pending", None)
                store.save()
        elif entry.get("active"):
            if entry.get("recovery_pending"):
                # The issue returned before recovery was reported; do not send stale reassurance.
                entry.pop("recovery_pending", None)
                store.save()
            deliver(entry, "", "⚠️ Техническая проблема радара\n"+entry["text"]+"\nЖурнал: "+url)
    if errors:
        raise RuntimeError("; ".join(errors))
