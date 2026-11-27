from datetime import datetime, timezone
from typing import List
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from pymongo import DESCENDING, MongoClient
import logging
import asyncio
import os
from typing import Optional
from fastapi.responses import Response

# 1. Inicializa o FastAPI
app = FastAPI(title="FrostSense API", version="1.0")

# 2. Configuração de CORS (Permite que o seu site React acesse a API sem bloqueio)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# 3. Conexão com o MongoDB Atlas
# ⚠️ ATENÇÃO: Substitua o link abaixo pelo link que você usou para conectar no Compass!
MONGO_URI = "mongodb+srv://pietroborgesia_db_user:frostsense@frostsense.rlokiva.mongodb.net/"

client = MongoClient(MONGO_URI)
db = client["frostsense_db"]
colecao_leituras = db["leituras"]

# Cria um índice decrescente na data para deixar as buscas rápidas
colecao_leituras.create_index([("timestamp", DESCENDING)])

# Limite de alerta (ex: se passar de -12°C, ativa o alerta)
LIMITE_TEMPERATURA_MAX = -12.0

# Configuração do Log de Auditoria (.log)
auditoria_logger = logging.getLogger("frostsense_auditoria")
auditoria_logger.setLevel(logging.INFO)
auditoria_logger.propagate = False

try:
    if not auditoria_logger.handlers:
        arquivo_handler = logging.FileHandler(
            "frostsense_auditoria.log", mode="a", encoding="utf-8"
        )
        formato_log = logging.Formatter(
            "%(asctime)s | %(levelname)s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
        arquivo_handler.setFormatter(formato_log)
        auditoria_logger.addHandler(arquivo_handler)
except Exception:
    pass

# Controle de conexão do ESP32 em memória
ultima_leitura_horario = datetime.now(timezone.utc)
esp32_desconectado = False


async def verificar_conexao_esp32():
    """Verifica a cada 30s se o ESP32 ficou mais de 60s sem enviar leituras."""
    global ultima_leitura_horario, esp32_desconectado
    while True:
        await asyncio.sleep(30)
        try:
            agora = datetime.now(timezone.utc)
            segundos_sem_dados = (agora - ultima_leitura_horario).total_seconds()
            if segundos_sem_dados > 60 and not esp32_desconectado:
                esp32_desconectado = True
                auditoria_logger.error(
                    "DESCONEXAO | Temp: N/A | ESP32 sem enviar dados ha mais de 60s"
                )
        except Exception:
            pass


@app.on_event("startup")
async def iniciar_monitoramento_auditoria():
    asyncio.create_task(verificar_conexao_esp32())


# 4. Modelos de Dados (Pydantic)
class LeituraEntrada(BaseModel):
    sensor_id: str = Field(..., example="freezer_01")
    temperatura: float = Field(..., example=-18.5)


class LeituraResposta(BaseModel):
    id: str
    sensor_id: str
    temperatura: float
    unidade: str
    status_alerta: bool
    timestamp: datetime


def formatar_leitura(doc) -> dict:
    return {
        "id": str(doc["_id"]),
        "sensor_id": doc["sensor_id"],
        "temperatura": doc["temperatura"],
        "unidade": doc.get("unidade", "C"),
        "status_alerta": doc["status_alerta"],
        "timestamp": doc["timestamp"],
    }


# 5. Rotas da API


@app.post("/leituras", response_model=LeituraResposta, status_code=201)
def registrar_leitura(dados: LeituraEntrada):
    """Recebe os dados do ESP32 e salva no MongoDB."""
    alerta = dados.temperatura > LIMITE_TEMPERATURA_MAX

    novo_documento = {
        "sensor_id": dados.sensor_id,
        "temperatura": round(dados.temperatura, 2),
        "unidade": "C",
        "status_alerta": alerta,
        "timestamp": datetime.now(timezone.utc),
    }

    resultado = colecao_leituras.insert_one(novo_documento)
    novo_documento["_id"] = resultado.inserted_id

    try:
        global ultima_leitura_horario, esp32_desconectado
        temp = novo_documento["temperatura"]

        if esp32_desconectado:
            esp32_desconectado = False
            auditoria_logger.info(
                f"RECONEXAO | Temp: {temp}°C | Comunicacao com ESP32 restabelecida"
            )

        ultima_leitura_horario = datetime.now(timezone.utc)

        if temp > 4.0:
            auditoria_logger.warning(
                f"ALERTA_QUENTE | Temp: {temp}°C | Temperatura acima de 4.0°C"
            )
        elif temp < 0.0:
            auditoria_logger.info(
                f"CONGELADOR_FORTE | Temp: {temp}°C | Temperatura abaixo de 0.0°C"
            )
    except Exception:
        pass

    return formatar_leitura(novo_documento)


@app.get("/leituras/atual", response_model=LeituraResposta)
def obter_leitura_atual(sensor_id: str = "freezer_01"):
    """Retorna a última leitura para exibir no painel principal do site."""
    doc = colecao_leituras.find_one(
        {"sensor_id": sensor_id}, sort=[("timestamp", DESCENDING)]
    )
    if not doc:
        raise HTTPException(
            status_code=404, detail="Nenhuma leitura encontrada."
        )
    return formatar_leitura(doc)


@app.get("/leituras/historico", response_model=List[LeituraResposta])
def obter_historico(sensor_id: str = "freezer_01", limite: int = 50):
    """Retorna as últimas 50 leituras para montar o gráfico do site."""
    cursor = (
        colecao_leituras.find({"sensor_id": sensor_id})
        .sort("timestamp", DESCENDING)
        .limit(limite)
    )
    return [formatar_leitura(doc) for doc in cursor]


def ler_e_filtrar_logs(
    data_inicio: Optional[str] = None,
    data_fim: Optional[str] = None,
    tipo: Optional[str] = None,
) -> List[dict]:
    """Lê e filtra os registros do arquivo frostsense_auditoria.log."""
    caminho_log = "frostsense_auditoria.log"
    if not os.path.exists(caminho_log):
        caminho_alt = os.path.join(os.path.dirname(__file__), "frostsense_auditoria.log")
        if os.path.exists(caminho_alt):
            caminho_log = caminho_alt
        else:
            return []

    registros = []
    try:
        with open(caminho_log, "r", encoding="utf-8") as f:
            for linha in f:
                linha_limpa = linha.strip()
                if not linha_limpa:
                    continue

                partes = [p.strip() for p in linha_limpa.split("|")]
                if len(partes) < 5:
                    continue

                data_hora, nivel, evento, temp_campo, mensagem = (
                    partes[0],
                    partes[1],
                    partes[2],
                    partes[3],
                    " | ".join(partes[4:]),
                )
                data_apenas = data_hora[:10]

                if data_inicio and data_apenas < data_inicio:
                    continue
                if data_fim and data_apenas > data_fim:
                    continue
                if tipo and tipo.upper() != "TODOS" and evento.upper() != tipo.upper():
                    continue

                temperatura_valor = temp_campo.replace("Temp:", "").strip()

                registros.append(
                    {
                        "data_hora": data_hora,
                        "nivel": nivel,
                        "evento": evento,
                        "temperatura": temperatura_valor,
                        "mensagem": mensagem,
                        "linha_bruta": linha_limpa,
                    }
                )
    except Exception:
        return []

    registros.reverse()
    return registros


@app.get("/logs")
def obter_logs_auditoria(
    data_inicio: Optional[str] = None,
    data_fim: Optional[str] = None,
    tipo: Optional[str] = None,
):
    """Retorna os registros do log de auditoria filtrados e ordenados do mais recente ao mais antigo."""
    registros = ler_e_filtrar_logs(data_inicio=data_inicio, data_fim=data_fim, tipo=tipo)
    return [
        {
            "data_hora": item["data_hora"],
            "nivel": item["nivel"],
            "evento": item["evento"],
            "temperatura": item["temperatura"],
            "mensagem": item["mensagem"],
        }
        for item in registros
    ]


@app.get("/logs/download")
def baixar_logs_auditoria(
    data_inicio: Optional[str] = None,
    data_fim: Optional[str] = None,
    tipo: Optional[str] = None,
):
    """Retorna os registros filtrados como arquivo .log para download."""
    registros = ler_e_filtrar_logs(data_inicio=data_inicio, data_fim=data_fim, tipo=tipo)
    conteudo = "\n".join(item["linha_bruta"] for item in registros)
    if conteudo:
        conteudo += "\n"

    return Response(
        content=conteudo,
        media_type="text/plain; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="relatorio_frostsense.log"'
        },
    )