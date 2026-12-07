# Orquestração de Servidores MCP (Model Context Protocol) via Docker

Este repositório centraliza, padroniza e gerencia a execução de todos os servidores MCP (Model Context Protocol) da infraestrutura local através do Docker Compose, utilizando um **Proxy Reverso Centralizador (Nginx)** com roteamento por path.

---

## 🔒 Diretrizes Arquiteturais & Regras de Segurança

### 1. Ponto Único de Entrada e Isolamento
- **Apenas o proxy reverso (`mcp-proxy`)** expõe portas para o host:
  - **`127.0.0.1:80:80`** — acesso exclusivo de `localhost`, **sem exigência de chave de API**.
  - **`${LAN_BIND_IP}:${LAN_PORT}:8080`** — acesso pela rede local (LAN), **exigindo `MCP_API_KEY` em 100% das rotas** (incluindo `/healthz` e `/`).
- **Nenhum serviço MCP expõe portas no host diretamente.** Todos operam em portas internas conectadas exclusivamente à rede `mcp-network`.

### 2. Autenticação na Rede (Chave de API Fixa)
- Configure a chave e o IP/porta de rede no arquivo `.env` (baseado em `.env.example`, ignorado pelo Git):
  ```env
  MCP_API_KEY=sua-chave-secreta
  LAN_BIND_IP=192.168.1.44
  LAN_PORT=80
  ```
  *(Caso o IP da máquina mude via DHCP ou queira ouvir em todas as interfaces de rede, use `LAN_BIND_IP=0.0.0.0` e `LAN_PORT=8080`.)*
- Clientes externos devem enviar a chave em um dos headers abaixo:
  - `Authorization: Bearer <MCP_API_KEY>`
  - `X-API-Key: <MCP_API_KEY>`
- Qualquer requisição pela rede sem chave válida retorna `401 Unauthorized`.

### 3. Roteamento por Path
- Não é necessário editar o arquivo `hosts` do sistema operacional.
- Cada serviço MCP é publicado em um prefixo próprio no Nginx através de arquivos modulares em `nginx/locations/<servico>.conf`.

---

## 📦 Serviços Publicados

| Serviço | Localhost (sem chave) | Rede / LAN (com API Key) | Endpoint MCP (HTTP / SSE) | Container Interno |
| :--- | :--- | :--- | :--- | :--- |
| **Índice do Proxy** | `http://localhost/` | `http://<LAN_IP>/` | N/A | `mcp-proxy` |
| **Calculadora** | `http://localhost/calc/` | `http://<LAN_IP>/calc/` | `/calc/mcp` | `mcp-calculator:3010` |
| **Time & Timezones** | `http://localhost/time/` | `http://<LAN_IP>/time/` | `/time/` ou `/time/sse` | `mcp-time:8000` |
| **Redmine (Somente Leitura)** | `http://localhost/redmine/` | `http://<LAN_IP>/redmine/` | `/redmine/mcp` ou `/redmine/sse` | `mcp-redmine:8000` |

### Configuração do Redmine (`.env`)
Defina no `.env` e reinicie o serviço (`docker compose up -d mcp-redmine`):
```env
REDMINE_URL=https://seu-redmine.exemplo.com
REDMINE_API_KEY=sua-chave-api-redmine
REDMINE_VERIFY_SSL=true
REDMINE_TIMEOUT=30
```
- **Tools (somente leitura / `GET`):** `list_issues`, `get_issue`, `search_redmine`, `list_projects`, `get_project`, `list_project_members`, `list_time_entries`, `get_metadata`.

---

## 🧩 Como Adicionar um Novo MCP

1. **Adicione o serviço no `docker-compose.yml`** usando apenas `expose:` (nunca `ports:`) conectado à `mcp-network`.
2. **Crie `nginx/locations/<servico>.conf`**:
   ```nginx
   location = /<servico> {
       return 301 /<servico>/;
   }

   location /<servico>/ {
       proxy_pass http://mcp-<servico>:<porta>/;
       proxy_http_version 1.1;

       proxy_set_header Connection '';
       proxy_buffering off;
       proxy_cache off;
       chunked_transfer_encoding on;

       proxy_set_header Host $host;
       proxy_set_header X-Real-IP $remote_addr;
       proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
       proxy_set_header X-Forwarded-Proto $scheme;
       proxy_set_header X-Forwarded-Prefix /<servico>;

       proxy_read_timeout 86400s;
       proxy_send_timeout 86400s;
   }
   ```
3. **Atualize o índice em `nginx/templates/default.conf.template`** e aplique:
   ```bash
   docker compose up -d
   docker compose restart mcp-proxy
   ```

---

## 🛠️ Comandos de Operação

```bash
# Iniciar ou atualizar containers
docker compose up -d

# Reaplicar template e reiniciar o proxy após alterar .env ou nginx/templates
docker compose up -d --force-recreate mcp-proxy

# Verificar status dos containers
docker compose ps

# Visualizar logs em tempo real
docker compose logs -f
```
