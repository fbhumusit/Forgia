from pathlib import Path

PAIRS = [
 ("eliminazione di %s/%s incompleta: %s", "deletion of %s/%s incomplete: %s"),
 ("soglia delle query lente di %s/%s salvata ma non applicata: %s", "slow-query threshold of %s/%s saved but not applied: %s"),
 ("domini di %s/%s salvati, ma il container non e' stato aggiornato: %s", "domains of %s/%s saved, but the container was not updated: %s"),
 ("assistente: %s, %s %s, %s token", "assistant: %s, %s %s, %s tokens"),
 ("registro delle azioni: scrittura non riuscita (%s %s)", "activity log: write failed (%s %s)"),
 ("Odoo %s/%s: sessione per %s pronta in %.1f s (metodo veloce, forma %s%s)", "Odoo %s/%s: session for %s ready in %.1f s (fast method, form %s%s)"),
 (", file dell'interfaccia caricati", ", interface files loaded"),
 ("Odoo %s/%s: metodo veloce non riuscito (%s), sessione anticipata non preparata", "Odoo %s/%s: fast method failed (%s), early session not prepared"),
 ("Odoo %s/%s: metodo veloce non riuscito (%s), sessione con odoo shell in %.1f s", "Odoo %s/%s: fast method failed (%s), session via odoo shell in %.1f s"),
 ("server di riserva: in attesa, nessuna istanza avviata", "standby server: waiting, no instance started"),
 ("database: aggiunta colonna %s", "database: added column %s"),
 ("impossibile rendere scrivibile %s", "cannot make %s writable"),
 ("build %s: rimessa in coda dopo il riavvio", "build %s: queued again after the restart"),
 ("Docker non raggiungibile: controlla /var/run/docker.sock", "Docker not reachable: check /var/run/docker.sock"),
 ("SSH per i collaboratori non avviato (porta %s)", "SSH for collaborators not started (port %s)"),
 ("riserva promossa: riavvio le istanze con i dati replicati", "standby promoted: restarting the instances with the replicated data"),
 ("database occupato: %s %s non riuscita", "database busy: %s %s failed"),
 ("raccolta delle metriche non riuscita", "metrics collection failed"),
 ("notifica %s non inviata: %s", "notification %s not sent: %s"),
 ("ssh: accesso revocato per %s su %s", "ssh: access revoked for %s on %s"),
 ("SSH per i collaboratori in ascolto sulla porta %s (pubblica %s)", "SSH for collaborators listening on port %s (public %s)"),
 ("standby: promozione avviata da %s", "standby: promotion started by %s"),
 ("standby: riavvio del branch %s non riuscito", "standby: restart of branch %s failed"),
 ("tls: il dominio e' cambiato, creo una nuova autorita' per %s", "tls: the domain changed, creating a new authority for %s"),
 ("tls: nuovo certificato per *.%s, valido fino al %s", "tls: new certificate for *.%s, valid until %s"),
 ("tls: rinnovo del certificato non riuscito", "tls: certificate renewal failed"),
 ("aggiornamento di Odoo %s", "Odoo %s update failed"),
 ("ERRORE: tempo massimo superato ({timeout // 60} minuti): fermo il processo", "ERROR: time limit exceeded ({timeout // 60} minutes): stopping the process"),
]

files = {p: p.read_bytes().decode("utf-8") for p in Path("app").rglob("*.py")}
changed = set()
for old, new in PAIRS:
    hits = [p for p, t in files.items() if old in t]
    if not hits:
        print("NOT FOUND:", old)
    for p in hits:
        files[p] = files[p].replace(old, new)
        changed.add(p)
        print("ok", p, "|", old[:55])
for p in changed:
    p.write_bytes(files[p].encode("utf-8"))
print(len(changed), "files changed")