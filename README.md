# Stock Monitor

Stock Monitor é uma aplicação web para acompanhar cotações de ativos brasileiros, configurar alertas de preço e consultar dividendos, JCP e rendimentos. O serviço funciona em segundo plano em Docker e envia notificações pelo Telegram. A interface permite administrar ativos, alertas e configurações pelo navegador.

> **Aviso sobre o projeto**
>
> Não sou programador e tenho conhecimentos básicos na área. Esta aplicação foi desenvolvida praticamente 100% com inteligência artificial (IA). Recomendo revisar a configuração e testar o projeto no seu próprio ambiente antes de utilizá-lo.

## Funcionalidades

- Cadastro, edição, pausa, reativação e exclusão de ações, FIIs, ETFs e BDRs.
- Alertas de preço acima ou abaixo do alvo, com rearme quando a condição deixa de ser verdadeira.
- Cotações com fonte, horário de referência, estado e progresso por ativo.
- Histórico de proventos com filtros e ordenação por ativo, tipo e datas.
- Sincronização diária de proventos e avisos de novos eventos, data-com e pagamento.
- Comandos Telegram para consultar preços e alertas, suspender mensagens e reativá-las.
- Contadores locais de consultas, limites configuráveis e modo claro ou escuro.
- SQLite persistente para configurações, histórico e estado dos alertas.

## Requisitos

- Servidor com Docker Engine e Docker Compose, inclusive Umbrel OS com suporte a Compose.
- Acesso de saída à internet para Yahoo Finance, brapi, Dados B3 e Telegram.
- Porta TCP 8080 disponível para a interface.
- Conta e chave da brapi para cotações de fallback dos ativos cobertos pelo plano.
- Chave da Dados B3 para rotas que exigem autenticação, incluindo alguns ETFs e BDRs.
- Token de um bot Telegram e Chat ID do destino para receber mensagens e usar comandos.

O modo simulado gera cotações locais e pausa a sincronização automática de proventos. A configuração de credenciais é feita na interface e armazenada no volume Docker. Não há credenciais no código publicado.

## Como funciona

### Cotações e alertas

O monitor consulta os ativos habilitados no intervalo configurado durante a janela de negociação definida no código. A janela padrão vai de segunda a sexta, das 10h às 17h no horário de Brasília, com feriados nacionais fornecidos pelo pacote `holidays`. Essa regra simplificada não representa todas as exceções do calendário da B3. A consulta manual pode ser executada fora da janela.

Cada ciclo consulta uma vez por ativo e compara o preço obtido com todos os seus alertas. Se a condição for atingida, o alerta envia uma mensagem e fica desarmado até a condição deixar de ser verdadeira. Se a consulta falhar, o último preço é preservado e pode aparecer como desatualizado.

### Yahoo Finance e yfinance

O Yahoo Finance é a fonte principal. A biblioteca Python `yfinance` consulta o histórico intradiário com `Ticker.history`, usando intervalo de um minuto e o último fechamento válido. Códigos brasileiros recebem o sufixo `.SA` quando necessário. Não é exigida chave do Yahoo. Ao detectar um bloqueio por excesso de requisições, o monitor pausa novas tentativas dessa fonte por 30 minutos.

O `yfinance` é um projeto independente e o acesso depende da disponibilidade do Yahoo. Consulte a [documentação e condições de uso do yfinance](https://ranaroussi.github.io/yfinance/).

### brapi

Quando o Yahoo não fornece uma cotação válida, o monitor tenta `GET /api/v2/stocks/quote` com o parâmetro `symbols` e a chave no cabeçalho `Authorization: Bearer`. O preço e o horário de referência vêm da resposta da brapi. A aplicação conta as tentativas locais da brapi, inclusive erros, e interrompe o fallback ao atingir o limite mensal configurado. O valor padrão local é 15.000 e deve ser ajustado ao plano contratado.

Consulte a [documentação da brapi](https://brapi.dev/docs) e as [condições do plano gratuito](https://brapi.dev/faq/api-e-gratis-mesmo).

### Dados B3

A Dados B3 fornece os proventos. Para ações, a aplicação usa `/empresas/{ticker}/dividendos` e filtra a classe da ação quando identificável. Para FIIs, consulta `/fiis/{ticker}` e lê os proventos recentes. Para ETFs e BDRs, consulta `/etfs/{ticker}` ou `/bdrs/{ticker}`, usando o cabeçalho `X-API-Key` quando necessário.

O histórico é salvo no SQLite. A primeira carga de um ativo fica silenciosa, assim como as atualizações repetidas no dia do cadastro. Novos eventos de ativos já acompanhados podem gerar avisos. Correções de valores e datas atualizam o registro sem aviso de alteração. Os lembretes de data-com e pagamento são deduplicados.

A aplicação sincroniza os ativos diariamente e permite sincronização manual. O limite diário local padrão é 200 chamadas. As tentativas são contadas antes da resposta, incluindo falhas. A cota reinicia à meia-noite no horário de Brasília. A cobertura depende do ativo e do serviço. Consulte a [documentação da Dados B3](https://dadosb3.com/api?lang=pt).

### Telegram

O bot usa a [Telegram Bot API](https://core.telegram.org/bots/api) para enviar mensagens com `sendMessage`, receber comandos por `getUpdates` e registrar o menu com `setMyCommands`. Apenas mensagens do Chat ID configurado são processadas. O recebimento por `getUpdates` requer que o bot não esteja usando um webhook ativo.

| Comando | Resultado |
| --- | --- |
| `/cotacoes` | Mostra os preços já salvos, sem consultar provedores de preços. |
| `/alertas` | Lista os alertas ativos e os preços salvos. |
| `/silenciar 2` | Suspende todas as mensagens do bot por duas horas. Aceita horas decimais. |
| `/reativar` | Encerra o silêncio imediatamente. |
| `/ajuda` | Exibe os comandos disponíveis. |

Avisos ocorridos durante o silêncio são descartados. O monitor continua consultando os dados. Enquanto estiver silenciado, o bot só responde ao comando de reativação.

## Instalação no Umbrel OS

1. Copie ou clone este repositório para uma pasta do Umbrel.
2. No terminal do Umbrel, entre na pasta que contém `docker-compose.yml`.
3. Inicie o serviço com Docker Compose.

```bash
cd /caminho/para/stock-monitor
sudo docker compose up -d --build
```

Abra `http://IP-DO-UMBREL:8080` no navegador. O contêiner tem política de reinício automático e usa o volume `stock-data` para persistência.

### Atualização de uma instalação existente

Mantenha o nome do projeto Compose usado na instalação para reutilizar o volume. Se a instalação existente usa o nome `aplicacao`, execute dentro da pasta do projeto.

```bash
sudo docker compose -p aplicacao up -d --build
sudo docker compose -p aplicacao ps
```

O nome do projeto pode ser conferido com `sudo docker inspect --format '{{ index .Config.Labels "com.docker.compose.project" }}' stock-monitor`. O volume contém o banco e a chave de criptografia. Preserve-o em backups. Evite `docker compose down -v`, que remove o volume.

### Configuração inicial

1. Abra **Configurações** e informe a chave da brapi e, se necessária, a chave da Dados B3. Ajuste os limites ao seu plano.
2. Crie um bot com `@BotFather`, inicie uma conversa ou adicione o bot ao grupo. Informe o token e o Chat ID do destino em **Configurações**.
3. Use os botões de teste das integrações. Os testes de APIs podem consumir a cota do provedor.
4. Cadastre os ativos e os alertas. A primeira sincronização de proventos ocorre em segundo plano.

## Dados e segurança

O banco fica em `/data/stock-monitor.sqlite3` e a chave Fernet em `/data/secret.key`, dentro do volume Docker. Tokens, chaves de API e Chat ID são criptografados no banco. O banco e a chave devem ser guardados juntos em um backup protegido. A criptografia não protege os dados de quem tem acesso ao volume completo.

A interface administrativa não possui autenticação própria. Use-a em uma rede confiável e configure autenticação e TLS em um proxy caso precise de acesso remoto. Não publique o volume, o banco, a chave de criptografia ou logs com informações sensíveis.

## Operação

```bash
sudo docker compose -p aplicacao logs -f stock-monitor
sudo docker compose -p aplicacao ps
```

Use o nome do seu projeto no lugar de `aplicacao` quando for diferente. O endpoint `/health` informa se o serviço está respondendo. As integrações externas dependem da rede, da cobertura dos provedores e das credenciais configuradas.
