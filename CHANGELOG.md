# 1.2.5 — 29/12/2026

- Corrige a voz picotada, principalmente a grave, com **Nivelar volume automaticamente** ligado. O realce de diálogos sumia e voltava no meio das palavras quando o sistema entregava o som em blocos de 1024 amostras ou mais, que é o padrão; agora há folga para o maior bloco.
- O nivelador não muda mais o volume dentro de cada ciclo da voz grave, o que deixava a fala áspera: a distorção medida em vozes de 75 a 140 Hz caiu de até 6,4% para menos de 0,5%, com a mesma resposta ao início das falas e dos efeitos.
- Pesa menos no computador: ao iniciar, o NolAudio mede a velocidade da máquina e, se a rede neural gastar mais de 10% de um núcleo, usa o modo leve de realce, que também ficou cerca de 30% mais barato. A rede nunca mais tem prioridade sobre os outros programas.
- Se o processamento atrasar, o realce sai de forma suave e só volta depois de um tempo sem falhas, em vez de ligar e desligar.
- No modo compatível, o processamento passa a ter prioridade de áudio, para o som não falhar com o computador ocupado.
- O log salvo informa o processador e o tipo de realce em uso.

# 1.2.4 — 29/12/2026

- O processamento volta sozinho depois de ligar o computador, sem abrir a janela: se o som não estiver pronto, o serviço continua tentando sem limite, a cada 2 segundos nas dez primeiras vezes e depois com pausas que dobram até 2 minutos. Ele não é mais desligado quando a saída demora. Abrir a janela faz uma nova tentativa na hora.
- A saída escolhida, como um HDMI, é lembrada enquanto está desconectada. Se ela demorar a aparecer, o som sai pela saída disponível e volta para a escolhida quando ela surgir, em vez de ficar na provisória. Reinícios do controle de áudio e atualizações do aplicativo também preservam essa escolha.
- Novo botão **Salvar log** na aba Configurações: gera um arquivo de texto com as saídas, placas, versões, ajustes e o que o NolAudio fez desde que ligou. O nome da pessoa, o do computador e os endereços Bluetooth são retirados, e nada é enviado automaticamente.

# 1.2.3 — 10/12/2026

- Inclui as correções das versões locais 1.2.1 e 1.2.2: sincronização do nível físico dos fones USB com o volume do sistema, recuperação de níveis internos divergentes no receptor e política de compatibilidade de mixer por dispositivo.
- Reduz o trabalho de monitoramento: consultas ao PipeWire/PulseAudio passam a responder a eventos, com verificações completas periódicas e retorno automático à sondagem anterior quando a assinatura falha.
- Evita reconstruir estados e rotas que não mudaram, preservando a recuperação de dispositivos, a sincronização física dos fones e o encaminhamento Line-in. A configuração de mixer estática é reutilizada somente nas leituras; toda escrita continua validando o dispositivo e o caminho ativos.
- Controles de volume e ganho permanecem interativos enquanto os comandos são processados; a interface agrupa ajustes, preserva o último valor escolhido e evita substituir ajustes com respostas antigas. Quando oculta, a janela reduz consultas e atualiza-se ao abrir.
- Evita reconstruções de listas e repinturas idênticas do medidor sem alterar sua precisão. Os algoritmos de ganho, equalização, dinâmica, diálogos e proteção contra clipping não foram modificados.

# 1.2.2 — 10/12/2026

- Permite preservar a política de volume físico por dispositivo: nível original de unidade ou reserva de compatibilidade para controles que precisam de um passo livre. A seleção é persistente e não migra os perfis das outras placas.
- A proteção contra divergência do mixer respeita o alvo real de cada perfil, inclusive o nível original de 100% quando a escala ALSA termina abaixo de 0 dB.
- Corrige também receptores USB cujo nível interno diverge do valor armazenado no cache do ALSA: após um ajuste de volume, reenvia o nível físico por meio de um único passo inferior seguro e restauração imediata, sem gerar eventos de volume nem alterar o nível lógico. Ajustes sucessivos são agrupados; o programa não reenvia continuamente quando o volume está parado.

# 1.2.1 — 10/12/2026

- Corrige divergência entre volume lógico e controles físicos ALSA reservados em dispositivos USB que também apresentam teclas multimídia de volume. O nível físico do caminho de reprodução ativo é restabelecido somente quando muda; os comandos de volume continuam com o desktop.
- Identifica dispositivos pela topologia e capacidades do hardware, sem lista de modelos, sem capturar teclas e sem modificar controles de microfone ou rotas inativas.
- Preserva silêncio, balanço e volume lógico durante correções normais; limita uma restauração potencialmente perigosa quando a atenuação física caiu muito e o volume lógico foi levado acima de 100%.

# 1.2.0 — 08/12/2026

- Nova aba Entradas para ouvir o Line-in junto com o áudio do computador, com volume, mudo e ganho de reprodução de 0 a 18 dB independentes.
- O destino da entrada pode acompanhar a saída padrão do sistema ou permanecer em uma saída específica, inclusive USB, analógica e HDMI, sem mudar o destino dos outros aplicativos.
- Encaminhamento mantido por um serviço da conta, inclusive com a janela fechada; reconexões recriam a rota sem recorrer ao microfone. Uma saída fixa desconectada aguarda seu retorno.
- A mistura fixa da placa é desativada durante a captura para evitar áudio simultâneo na caixa ao usar um fone USB. A interface mostra o destino efetivamente conectado.
- Pacotes incluem o suporte de encaminhamento e a dependência ALSA de controle. A desinstalação remove também o serviço e os ajustes da entrada.

# 1.1.3 — 05/12/2026

- Substitui o nivelador antigo pelos módulos reais **LSP Sidechain Dynamics Processor Stereo e Limiter Stereo**, com transferência, antecipação e sobreamostragem configuradas para a reprodução de filmes. O controle de volume, curva, balanço e mute permanecem sob controle do NolAudio. A resposta ao início da fala ou do efeito não depende mais de uma média lenta da cena anterior.
- O realce opcional de diálogos utiliza o modelo **DPDFNet 2 HR** e o runtime nativo oficial (Apache-2.0) em 48 kHz e CPUs x86-64 compatíveis. Soma a estimativa ao estéreo original alinhado; a inferência acontece fora do callback de áudio e, em caso de atraso, o áudio seco continua audível. Sistemas incompatíveis mantêm o foco espectral.
- O DSP informa sua latência efetiva ao PipeWire recente. Cerca de 28–31 ms sem foco e 108–111 ms com modelo neural a 48 kHz. A dinâmica original permanece idêntica quando o nivelador está desligado.
- O pacote instala a dependência oficial `lsp-plugins-ladspa`. Atualizações na conta não alteram o áudio quando faltar a biblioteca; instale o novo pacote de distribuição uma vez nesses casos.
- Testes de regressão medem os primeiros 50 ms de diálogos e efeitos, cortes repetidos, trilha e fala simultâneas, picos, preservação de volume e estabilidade da inferência.

# 1.1.2 — 05/12/2026

- Substitui o nivelador da versão 1.1.0/1.1.1 por um único estágio de ganho, dinâmica e proteção antecipada de picos. A antiga redução de ganho instantânea causava descontinuidades audíveis; a recuperação de vários segundos do segundo estágio atenuava diálogos após efeitos.
- Eleva passagens baixas com ganho adicional limitado, recuperação após efeitos e transições suaves, sem reduzir indiscriminadamente a intensidade de todo o conteúdo. O volume do sistema continua determinando a intensidade de reprodução.
- Com o nivelador ativo, a nova opção **Priorizar diálogos sobre a trilha estéreo** analisa coerência estéreo e atividade de fala em frequência e tempo para reduzir mascaramento simultâneo. A análise espectral, dinâmica e proteção de picos são coordenadas na mesma instância DSP; não há outro limitador. Não promete separar fontes perfeitamente quando já estão misturadas no mesmo espaço estéreo. Pode ser desligada sem desativar o nivelamento.
- Preserva exatamente o processamento musical e a curva de volume quando o nivelador está desligado. A opção na aba Equalizador, a seleção automática no preset Filme e as preferências existentes são mantidas.
- Testes de dinâmica com falas, música, efeitos, picos repetidos, mudanças de cena, diversos níveis de volume e regressões de descontinuidade; validação também em PipeWire antigo isolado.

# 1.1.1 — 05/12/2026

- Corrige a instalação em português e outros idiomas com separador decimal por vírgula: o pactl 15.99 do Pop!_OS 22.04 gerava JSON inválido. As consultas usam um locale independente sem alterar o idioma do sistema.
- Usa o volume inteiro nativo do PulseAudio/PipeWire, evitando que versões antigas do pactl interpretem porcentagens fracionárias como decibéis. Preserva volume, balanço e mudo; permite voltar a subir o volume a partir de zero.
- Exibe uma única entrada **NolAudio** no menu de aplicativos. Na primeira execução, **Ativar NolAudio** prepara o processamento e abre o aplicativo automaticamente. Atualizações permanecem dentro do aplicativo.
- Validação de instalação limpa, ativação, volume, equalizador/nivelador, desativação, reativação e desinstalação com o PipeWire, WirePlumber e pactl originais do Pop!_OS 22.04 em ambiente isolado e locale pt_BR.

# 1.1.0 — 05/12/2026

- **NolAudio** é o novo nome do Open Audio Bridge. O canal de atualização, identificadores dos pacotes e configurações existentes são preservados.
- Novo **Nivelar volume automaticamente**, na aba Equalizador: reduz a diferença entre falas baixas, música e efeitos intensos. Disponível em qualquer preset, mesmo sem equalização de timbre; ativa por padrão ao selecionar Filme, e pode ser desligado manualmente. Os modos musicais, o equalizador e a proteção antecipada de picos continuam independentes.
- Modo de compatibilidade para PipeWire 1.0+ e WirePlumber 0.4+ (incluindo a pilha de áudio do Pop!_OS 22.04), com saída virtual NolAudio e processamento equivalente. Sistemas recentes continuam usando a integração nativa em PipeWire 1.6+ e WirePlumber 0.5.15+. Não instala repositórios de áudio externos.

# 1.0.3 — 04/12/2026

- Corrige a abertura indevida da janela do OAB ao clicar em notificações de outros aplicativos no KDE/Qt 5. Os avisos de atualização usam o identificador retornado pelo servidor de notificações e só aceitam as próprias ações; o clique no ícone da bandeja continua funcionando normalmente.
- Preserva notificações e atualizações automáticas, preferências, configurações e motor de áudio. Não altera a qualidade de reprodução.

# 1.0.2 — 30/11/2026

- Melhora a compatibilidade com controles físicos de volume de dispositivos ALSA, como headsets USB que avisam que o volume físico está no máximo mesmo quando o volume do sistema ainda pode subir. A escala de cada controle é consultada automaticamente, sem regras por fabricante ou modelo. Quando a posição de 0 dB coincide com o limite superior, reserva-se um passo físico inferior que não produz mudo nem atenuação excessiva.
- Migra os perfis nativos existentes quando a saída estiver disponível; dispositivos desconectados serão preparados quando voltarem. A política de áudio é recarregada somente quando o perfil muda, com recuperação dos níveis, rotas e perfis anteriores em caso de falha.
- Processamento de áudio, curva, equalizador, presets, captura e preferências mantidos. A atenuação física adicional é limitada a um passo por controle elegível; o nível analógico máximo pode ficar ligeiramente menor. Controles sem uma escala compatível não são alterados por esta correção.

# 1.0.1 — 27/11/2026

- Corrige a restauração do volume de saída ao ligar ou reiniciar o computador. A integração nativa aguarda a estabilização da saída e guarda o último nível, balanço e mudo por dispositivo e porta; ajustes feitos durante a sessão continuam sob controle do sistema.
- Notifica sobre releases estáveis disponíveis. Os avisos podem permanecer ativos mesmo com a instalação automática desligada, e cada versão é anunciada uma vez. A aba Atualizações e o menu da bandeja permitem abrir o atualizador.
- Sem mudanças no processamento sonoro, nos presets ou na curva de volume.

# 1.0.0 — 25/11/2026

**Primeira versão estável do Open Audio Bridge.**

A versão 1.0.0 consolida a experiência validada pelo mantenedor e pelos primeiros usuários. É a mesma implementação aprovada na 0.7.2, sem mudanças no processamento sonoro ou na interface.

- Integração nativa com as saídas e o volume do sistema, acompanhando automaticamente a saída padrão ou permitindo selecionar uma saída fixa.
- Ganho adaptativo com proteção de picos, modos musicais, amplitude estéreo e equalizador independente de dez bandas com presets.
- Interface responsiva, transições suaves entre presets, medidores de energia por banda em tempo real e ícone de bandeja com início opcional.
- Instaladores de arquivo único para Debian/Ubuntu/Tuxedo OS compatíveis e Arch Linux, com atualizações automáticas e preservação das instalações gerenciadas.
- Requisitos mantidos: PipeWire 1.6+ e WirePlumber 0.5.15+. Validação em Tuxedo OS/KDE; empacotamento e abertura do instalador também testados no Arch pelo CI.

As próximas versões serão dedicadas a melhorias e correções de acordo com o uso real e a compatibilidade dos sistemas.

# 0.7.2 — 25/11/2026

- Interface do equalizador permanece responsiva ao ativar, desativar, trocar presets e ajustar as bandas, mesmo durante a aplicação do processamento. Alterações sucessivas são reunidas na configuração mais recente, sem que respostas atrasadas sobrescrevam os ajustes.
- Transição visual suave de 480 ms dos dez cursores ao selecionar um preset, validada no tema Breeze do KDE e no Fusion. A animação não aplica ganhos intermediários ao DSP.
- Medidores de energia real nas dez bandas da saída selecionada (−80 a 0 dBFS), independentes dos cursores de ganho. O monitor opera somente em memória, não captura o microfone e é suspenso quando a aba não está visível ou não há reprodução.
- Cabeçalho com duas linhas permanentes: o estado pode mudar para “Aplicando…” sem ocultar a saída selecionada ou deslocar as abas e os controles.
- Motor de áudio, curva de volume, presets, proteção de picos, seleção de saída e configurações da 0.6.1 preservados. Atualizações de instalações gerenciadas não exigem desinstalar a versão anterior.

# 0.6.1 — 25/11/2026

- Atualizações nativas preservam os perfis de áudio já preparados e suspendem apenas o processamento do Open Audio Bridge, evitando recriar as saídas e reiniciar desnecessariamente o WirePlumber.
- Atualizações automáticas aguardam pausa tanto na reprodução quanto na captura, incluindo chamadas e fluxos ativos silenciados. Quando não é possível confirmar o estado, a instalação é adiada.
- Quando uma mudança de perfil exigir reinício do gerenciador de áudio, são preservadas as rotas dos fluxos que continuam conectados e as saídas/entradas padrão.
- Testes de atualização e restauração sem reinício do servidor de áudio. O motor de processamento musical da 0.6.0 permanece inalterado.

# 0.6.0 — 25/11/2026

- Substitui a compressão e a dupla limitação do fluxo nativo por um ganho estéreo adaptativo único, com antecipação de picos, interpolação 4× e recuperação lenta para preservar contrastes musicais.
- A curva de volume mantém sua progressão; o reforço de até 18 dB passa a representar o ganho máximo disponível de acordo com a margem do sinal.
- Novo painel de experiência musical, com modos de timbre adaptativo Quente e Eletrônica e amplitude estéreo ajustável, independentes do EQ manual.
- Mantém o volume e os dispositivos do KDE, preferências da instalação e curva do usuário; novos efeitos começam desligados na migração.
- Novos testes de espectro, dinâmica, transientes, picos interamostras, silêncio e integração. Reprodução e qualidade sonora validadas pelo usuário no Tuxedo OS/KDE.

# 0.5.2 — 24/11/2026

- Pacote nativo `.pkg.tar.zst` para Arch Linux, com dependências declaradas e o mesmo instalador gráfico usado no Debian/Tuxedo.
- Releases incluem o pacote pronto e a receita `PKGBUILD` com SHA256 das fontes. A aplicação mantém suas atualizações automáticas na conta do usuário.
- CI constrói e testa em Arch, instala com pacman e verifica a janela do instalador antes de publicar. O teste não valida reprodução em hardware real no Arch.
- Documentadas instalação, migração sem desinstalar uma versão gerenciada e remoção. Sem publicação no AUR nesta versão.

# 0.5.1 — 24/11/2026

- Nova aba Configurações, com o botão Desinstalar fora da área principal de controle do áudio.
- Opção Iniciar com o sistema controla o ícone e o processamento na próxima sessão, sem interromper o áudio atual.
- A preferência é preservada nas atualizações. Abrir pelo menu permite usar o programa manualmente sem reativar a inicialização automática.
- Atualizações preservam também o processamento parado, evitando iniciar o áudio de quem optou por não abrir o programa na sessão.

# 0.5.0 — 23/11/2026

- Atualização automática pelas releases estáveis oficiais do GitHub, com conferência de versão e SHA256, extração segura e bloqueio de instalações simultâneas.
- Busca a cada seis horas; instalações pendentes aguardam pausa na reprodução, com nova tentativa a cada quinze minutos. Atualização manual disponível na nova aba Atualizações.
- Preserva presets, volumes, ganho, preferência de atualização e estado ativado/desativado. Backups e restauração continuam disponíveis.
- Interface recarrega após atualizar, mantendo janela/bandeja. Correção na restauração para preservar as travas de operações concorrentes.
- Novo instalador .deb para Tuxedo/Ubuntu/Debian compatíveis, com dependências declaradas. A aplicação e seu atualizador funcionam na conta do usuário; o .deb é um instalador, não um repositório APT.
- Exige PipeWire 1.6+ e WirePlumber 0.5.15+. Quem usa 0.4 ou anterior precisa instalar esta versão uma vez para habilitar a atualização automática.

# 0.4.0 — 23/11/2026

- Ganho protegido separado do equalizador de timbre: reforço ajustável de 0 a 18 dB, mantendo a pré-equalização leve existente.
- Nova aba Equalizador com dez bandas, presets Neutro, Música, Rock, Pop, Funk, Filme e Voz, e ajuste Personalizado de −6 a +6 dB.
- Presets próprios; alterar o timbre não muda ganho nem volume do KDE. Bypass do equalizador preserva a curva escolhida.
- Equalizador depois do volume e antes da proteção final de −4 dBFS. Transições silenciadas e persistência dos ajustes nas atualizações.
- Atualização e restauração dos plugins substituem os arquivos de forma atômica, preservando bibliotecas que o servidor de áudio ainda tenha carregadas.
- Bandeja, saída padrão automática e controle único de volume mantidos. Equalizador inicialmente desligado para preservar o som anterior.

# 0.3.1 — 23/11/2026

- Restaurado o ícone do Open Audio Bridge na bandeja por padrão, incluindo início com a sessão.
- Fechar a janela mantém o ícone disponível para reabrir os controles.
- O volume e a saída continuam integrados ao KDE; o ícone não cria outro dispositivo de áudio.

# 0.3.0 — 23/11/2026

- Processamento dentro das saídas reais do PipeWire, sem dispositivo virtual ou segundo controle de volume.
- “Padrão do sistema” acompanha a seleção do KDE; saída fixa opcional restringe o efeito sem forçar o destino dos aplicativos.
- Janela controla o mesmo volume e mudo do KDE. Bandeja opcional, desativada por padrão.
- Preserva equalização, dinâmica, curva +20 pontos e proteção final de picos em −4 dBFS.
- Migração reversível das versões anteriores, com cópias de segurança; perfis de reprodução privados preservam os controles do microfone.
- Exige PipeWire 1.6+ e WirePlumber 0.5.15+. Validado com HyperX USB e HDMI no Tuxedo OS. Saídas surround e volume Bluetooth por hardware ainda não são suportados.

# 0.2.3 — 22/11/2026

- Curva corrigida conforme a intenção esclarecida: +20 pontos percentuais, não multiplicação por dois. 80% → antigos 100%; 100% → antigos 120%.
- Entrada gradual do reforço entre 0% e 20%, preservando silêncio e continuidade.
- Migração das duas curvas anteriores preserva o nível quando alcançável; níveis maiores são reduzidos ao novo máximo.

# 0.2.2 — 22/11/2026

- Corrigida a curva Reforçada: a equivalência de 2× continua até o topo (40% → 80%, 100% → 200%, 150% → 300%), antes da proteção final.
- Removida a redução progressiva do reforço acima de 40%; ganho continua aumentando entre 80% e 100%.
- Atualização permitida com a saída salva temporariamente desconectada, mantendo o destino.
- Atualizações preservam o nível de escuta anterior por conversão única da porcentagem.
- Troca para a curva Padrão respeita seu alcance máximo; interface e documentação explicam a diferença.

# 0.2.1 — 22/11/2026

- Controle liberado até 150% no aplicativo e no KDE, sem retorno automático a 100%.
- Curva 0–100% preservada; faixa adicional passa pela proteção final de picos.
- Volumes ampliados preservados na reinicialização e na troca de curva.

# 0.2.0 — 22/11/2026

- Saída padrão integrada ao KDE, curva 40% ≈ antigos 80%, 0% mudo e máximo preservado.
- Controle de volume depois da dinâmica e proteção final.
- Instalação gráfica, janela, bandeja, seleção de saída e restauração/desinstalação.
- Migração sem duplicar o filtro antigo; reconhecimento do plugin legado após desinstalação.
- Espera/reconexão de dispositivo, limitação de volume acima de 100%, transições silenciadas e recuperação de falha.
