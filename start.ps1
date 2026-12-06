docker compose up -d
Start-Sleep -Seconds 5
docker exec cockroach-node1 ./cockroach init --insecure --host=node1:26257 2>$null
Write-Host "Cluster is up. UI: http://localhost:8080 | HAProxy stats: http://localhost:8404 | SQL: localhost:26257"
