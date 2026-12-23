# NC Inovar Agente

Liga este Home Assistant ao **NC Inovar - HA Manager**, através do NetBird. Só faz ligações para o painel da NC Inovar. Não abre portas para a Internet.

## Instalar

1. Confirme que a aplicação **NetBird** está ligada neste Home Assistant.
2. No HA Manager, abra o cliente, separador **Preparação**, e carregue em **Criar código de ligação**.
3. Aqui, no separador **Configuração**, cole a linha completa em **Código de ligação** e guarde.
4. No separador **Informações**, active **Iniciar no arranque**, **Watchdog** e **Mostrar na barra lateral**. Inicie a aplicação.
5. No registo deve aparecer `Connected to HA Manager`. Depois disso o código já não serve para nada e pode apagá-lo.

## Para o cliente

Quando a NC Inovar precisa de ver o ecrã, ou de trabalhar fora do horário combinado, aparece um pedido no Home Assistant. Abra **NC Inovar** na barra lateral e escolha **Aceitar** ou **Recusar**. O acesso termina sozinho à hora indicada e pode ser terminado antes, no mesmo sítio.

## O que esta aplicação pode fazer

- ler o estado do servidor, dos dispositivos Zigbee e das automações;
- criar, enviar, apagar e repor cópias de segurança;
- instalar actualizações;
- instalar, repor, ligar, desligar ou apagar automações;
- ligar o HA-MCP por tempo limitado e desligá-lo no fim;
- pedir actualizações de firmware Zigbee;
- mostrar pedidos ao cliente e abrir o ecrã depois de ele aceitar.

Qualquer outro pedido é recusado aqui, mesmo que venha do painel.

## Opções

| Opção | Para que serve |
|---|---|
| Código de ligação | Linha criada no HA Manager. Serve uma vez, durante 15 minutos. |
| Tópico do Zigbee2MQTT | Altere só se mudou o tópico base no Zigbee2MQTT. |
| Avisar estes telemóveis | Serviços `notify.…` que recebem os pedidos de acesso. |
| Manter o HA-MCP desligado | Desliga o HA-MCP sempre que não há uma sessão autorizada. |

## Portas

Só abrem no endereço NetBird, só durante o tempo autorizado e só para o computador autorizado.

| Porta | Uso |
|---|---|
| 18123 | Ecrã do Home Assistant, depois de o cliente aceitar |
| 18583 | HA-MCP, durante uma sessão Claude |
