# Diagnóstico do atraso nos downloads da CVM

## Problema

O atraso observado foi compatível com uma falha na rota IPv6 deste ambiente.
Durante a análise, conexões IPv6 com o Cloudflare ficaram sem resposta, enquanto
o mesmo link da CVM respondeu por IPv4. O HTTPX também demorou mais na conexão
padrão do que no teste com IPv4.

O link do arquivo ITR 2025 respondeu com HTTP 200 e tamanho de 31,7 MB. O
download completo por IPv4 levou menos de um segundo. Esses testes não apontaram
uma nova restrição da CVM; indicaram um problema de conectividade IPv6 no
ambiente usado para executar o pipeline.

## Correção

O downloader agora tenta primeiro uma conexão IPv4 e usa o transporte padrão
como alternativa se a conexão IPv4 falhar. O tempo limite para estabelecer a
conexão é de 5 segundos; o tempo limite das demais etapas continua em 300
segundos. Essa lógica está em `_stream_get`, em
`src/cvmdata/ingestion/downloader.py`, e é usada tanto para os ZIPs financeiros
quanto para os arquivos cadastrais.

Com isso, uma rota IPv6 sem resposta não precisa atrasar cada download. A
alternativa padrão mantém o suporte a ambientes onde a conexão IPv4 não está
disponível.
