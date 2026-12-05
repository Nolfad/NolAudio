#!/usr/bin/env python3
import sys,subprocess
from pathlib import Path
ROOT=Path(__file__).resolve().parent
try:from PyQt5 import QtCore,QtWidgets as W
except ImportError:
 message='Falta o componente gráfico PyQt5. No Tuxedo/Ubuntu, instale python3-pyqt5 e gcc; no Arch Linux, python-pyqt5 e gcc pelo gerenciador de pacotes.'
 try:subprocess.run(['kdialog','--error',message])
 except OSError:print(message,file=sys.stderr)
 sys.exit(1)
class Installer(W.QWidget):
 def __init__(self):
  super().__init__();self.setWindowTitle('NolAudio');self.resize(500,270)
  layout=W.QVBoxLayout(self);layout.setContentsMargins(28,25,28,25);layout.setSpacing(18)
  title=W.QLabel('NolAudio');title.setStyleSheet('font-size:24px;font-weight:600');layout.addWidget(title)
  self.text=W.QLabel('Bem-vindo ao NolAudio. Para começar, prepare o processamento de áudio na sua conta. Sistemas recentes usam a própria saída de áudio; versões antigas usam uma saída virtual de compatibilidade.\n\nA configuração anterior fica guardada para restauração. As atualizações podem ser gerenciadas na aba Atualizações do aplicativo.');self.text.setWordWrap(True);layout.addWidget(self.text)
  self.button=W.QPushButton('Ativar NolAudio');layout.addWidget(self.button);self.button.clicked.connect(self.install)
  self.process=QtCore.QProcess(self);self.process.finished.connect(self.done)
  self.process.errorOccurred.connect(lambda _:self.failed(self.process.errorString()))
 def closeEvent(self,event):
  if self.process.state()!=QtCore.QProcess.NotRunning:
   event.ignore();self.text.setText('Aguarde a instalação terminar para fechar esta janela.');return
  event.accept()
 def install(self):
  self.button.setEnabled(False);self.text.setText('Preparando o áudio… Pode haver uma breve interrupção.');self.process.start(sys.executable,[str(ROOT/'bridge.py'),'install'])
 def failed(self,message):self.text.setText(message);self.button.setEnabled(True)
 def done(self,code,_):
  if code:self.failed(bytes(self.process.readAllStandardError()).decode(errors='replace'));return
  self.text.setText('NolAudio pronto. Abrindo o aplicativo…');self.button.setText('Abrir NolAudio');self.button.setEnabled(True);self.button.clicked.disconnect();self.button.clicked.connect(self.open);self.open()
 def open(self):
  path=Path.home()/'.local/share/open-audio-bridge/app/gui.py'
  if path.is_file() and QtCore.QProcess.startDetached(sys.executable,[str(path)]):self.close()
  else:self.text.setText('A configuração terminou, mas não consegui abrir o NolAudio. Tente abrir novamente.')
if __name__=='__main__':
 app=W.QApplication(sys.argv);app.setApplicationName('NolAudio');app.setDesktopFileName('open-audio-bridge');window=Installer();window.show();sys.exit(app.exec_())
