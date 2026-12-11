1. **Схема Qdrant-коллекции `knowledge`:** payload = `document_id, version, status, scope, tenant_id, title, source_kind`, вектор — эмбеддинг текста. Фильтры: `status == current`, `scope in (public, tenant)`, `tenant_id == user.tenant_id OR scope == public`. Документы `obsolete` **исключаются** из выдачи, но можно хранить для трассировки.
2. **Схема PostgreSQL:**
   - `sessions(session_id, user_id, created_at)`
   - `messages(id, session_id, role, content, created_at, trace_id)`
   - `memories(id, user_id, fact, embedding, created_at, updated_at)`
   - `tickets(ticket_id PK, user_id, tenant_id, service_id, subject, description, priority, status, idempotency_key UNIQUE, created_at)`
   - `idempotency(key PK, response_json, created_at)`
3. **HTTP-сервис предметной области** (порт, эндпоинты): `GET /accounts/{tenant_id}`, `GET /identities/{user_id}`, `GET /service_status?service_id=&region=`, `GET /tickets/{ticket_id}`, `POST /tickets` (с `Idempotency-Key`), `POST /reset` (для тестов).
4. **Порядок реализации:** HTTP-сервис → compose/Makefile → RAG → 6 rag-кейсов → 4 tools-кейса → память → actions → access/injection/conflict/unknown.

