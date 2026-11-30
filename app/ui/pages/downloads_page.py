"""Queue-first Downloads destination; settings and source search stay separate."""
from pathlib import Path
from PyQt5.QtCore import Qt,QAbstractTableModel,QModelIndex,QTimer,QUrl
from PyQt5.QtGui import QDesktopServices
from PyQt5.QtWidgets import QWidget,QFrame,QScrollArea,QVBoxLayout,QHBoxLayout,QLabel,QPushButton,QComboBox,QTableView,QHeaderView,QAbstractItemView,QMenu,QInputDialog,QLineEdit,QSpinBox,QAbstractSpinBox,QGridLayout,QFileDialog
from app.ui.components.message_boxes import AppMessageBox as QMessageBox
from app import db
from app.core import downloads,download_queue
from app.core.storage import format_bytes,format_rate
from app.ui.io_task import IOTask,track,start
from app.ui.downloads import monitor,TorrentFilesDrawer,open_downloads
from app.ui.download_setup import open_setup
from app.ui.navigation import navigate
from app.ui.icons import icon


def transfer_icon(label):
    """Shared download actions use the application's SVG icon set."""
    from app.ui.home_style import colors
    name={'pause':'pause','resume':'play','stop':'stop','retry':'retry','choose files':'files',
          'more':'more','refresh':'refresh','move completed to library':'move',
          'setup guide':'settings','pause all':'pause','clear completed':'check',
          'all transfers':'downloads','active':'play','paused / stopped':'pause',
          'completed':'check','incomplete or missing':'info','browse…':'organizer',
          'save preferences':'check','continue setup guide':'chevron-right',
          'all download settings':'settings'}.get(label.casefold())
    if name is None:
        name='trash' if 'Recycle Bin' in label else 'organizer' if 'folder' in label else 'plus' if 'Add' in label else 'settings'
    return icon(name,colors()['text'])


class QueueModel(QAbstractTableModel):
    headers=['Anime / release','Episodes','Progress','Downloaded / total','Speed','Remaining','Status']
    def __init__(self,parent=None): super().__init__(parent);self.rows=[]
    def rowCount(self,parent=QModelIndex()): return 0 if parent.isValid() else len(self.rows)
    def columnCount(self,parent=QModelIndex()): return len(self.headers)
    def headerData(self,section,orientation,role=Qt.DisplayRole):
        if role==Qt.DisplayRole and orientation==Qt.Horizontal:return self.headers[section]
    def data(self,index,role=Qt.DisplayRole):
        if not index.isValid():return None
        item=self.rows[index.row()]
        if role==Qt.UserRole:return item
        if role not in (Qt.DisplayRole,Qt.ToolTipRole,Qt.AccessibleTextRole):return None
        episodes=item.get('episode_keys') or []
        from app.core.download_discovery import coverage_label
        label=coverage_label(episodes)
        progress,downloaded,total=download_queue.progress_values(item)
        size=(format_bytes(downloaded) if downloaded is not None else '—')+' / '+(format_bytes(total) if total is not None else '—')
        eta=item.get('eta');remaining=f'{eta//60}m {eta%60}s' if isinstance(eta,int) and 0<=eta<8640000 else '—'
        values=[('18+ · ' if item.get('is_adult') else '')+item['title']+('\n'+item['release_title'] if item.get('release_title') else ''),label,f"{progress:.0%}",size,
                format_rate(item.get('download_rate')),remaining,download_queue.status(item)]
        if role==Qt.ToolTipRole:return '\n'.join([str(v) for v in values]+[item['destination'],item.get('integrity_error') or '', 'Select this transfer to use the Pause, Resume, Stop, Retry, Choose files and More controls.'])
        return values[index.column()]


class DownloadsPage(QWidget):
    def __init__(self,parent=None):
        super().__init__(parent);self._queue_worker=None;self.items=[]
        from app.core.adult_content import is_adult_unlocked
        self._adult_visible=is_adult_unlocked()
        self.setObjectName('downloads_page')
        self.setAttribute(Qt.WA_StyledBackground,True)
        from app.ui.home_style import load_fonts
        from app.ui.components.flow_layout import FlowLayout
        load_fonts();box=QVBoxLayout(self);box.setContentsMargins(20,20,20,24);box.setSpacing(20)
        header=FlowLayout();title=QLabel('Downloads & Transfers');title.setObjectName('transfer_heading');header.addWidget(title)
        controls=QWidget();controls.setObjectName('transfer_clear');controls.setProperty('homeAlignRight',True);actions=QHBoxLayout(controls);actions.setContentsMargins(0,0,0,0)
        for label,callback in [('Setup Guide',lambda:open_setup(self)),('Add download',self.add),('Pause all',lambda:self.bulk('pause')),('Clear completed',lambda:self.bulk('clear_completed'))]:
            button=QPushButton(label);button.setMinimumHeight(44);button.setCursor(Qt.PointingHandCursor);button.clicked.connect(callback);actions.addWidget(button)
            if label=='Add download':button.setProperty('accent',True)
        header.addWidget(controls);box.addLayout(header)
        self.summary=QLabel('Your download queue is saved across restarts.');self.summary.setObjectName('transfer_meta');self.summary.setWordWrap(True);box.addWidget(self.summary)
        filters=FlowLayout();self.filter=QComboBox(self);self.filter.addItems(['All','Active','Paused / stopped','Completed','Failed / missing files']);self.filter.hide()
        self.filter.currentIndexChanged.connect(self.render);self.filter_buttons=[]
        for number,label in enumerate(['All Transfers','Active','Paused / stopped','Completed','Incomplete or Missing']):
            button=QPushButton(label);button.setProperty('chip',True);button.setCheckable(True);button.clicked.connect(lambda checked=False,n=number:self.filter.setCurrentIndex(n));self.filter_buttons.append(button);filters.addWidget(button)
        box.addLayout(filters)
        columns=QHBoxLayout();columns.setSpacing(20);left=QWidget();left.setObjectName('transfer_clear');queue_box=QVBoxLayout(left);queue_box.setContentsMargins(0,0,0,0);queue_box.setSpacing(12);columns.addWidget(left,2)
        self.model=QueueModel(self);self.table=QTableView();self.table.setModel(self.model)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows);self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setTextElideMode(Qt.ElideRight);self.table.setWordWrap(False);self.table.setShowGrid(False);self.table.verticalHeader().hide();self.table.verticalHeader().setDefaultSectionSize(64)
        self.table.horizontalHeader().hide()
        for i in range(1,7):self.table.setColumnHidden(i,True)
        self.table.horizontalHeader().setSectionResizeMode(0,QHeaderView.Stretch)
        from app.ui.components.transfer_row import TransferDelegate
        delegate=TransferDelegate(self.table);delegate.action_requested.connect(self.row_action);self.table.setItemDelegateForColumn(0,delegate)
        self.table.setContextMenuPolicy(Qt.CustomContextMenu);self.table.customContextMenuRequested.connect(self.row_menu)
        self.table.setAccessibleName('Saved downloads and transfer activity');queue_box.addWidget(self.table,1)
        self.empty=QLabel('No downloads yet. Start with Setup Guide, or open an anime and choose Find Download Files.');self.empty.setWordWrap(True);queue_box.addWidget(self.empty)
        from app.ui.components.paper_card import PaperCard
        self.guide=PaperCard();self.guide.setObjectName('transfer_panel');self.guide.setMinimumWidth(300);self.guide.setMaximumWidth(460);guide=QVBoxLayout(self.guide);guide.setContentsMargins(30,30,30,30);guide.setSpacing(20)
        eyebrow=QLabel('/// AUTOMATION ROUTING');eyebrow.setObjectName('download_guide_eyebrow');guide.addWidget(eyebrow)
        heading=QLabel('Guided Download Setup');heading.setObjectName('download_guide_heading');heading.setWordWrap(True);guide.addWidget(heading)
        note=QLabel('Destination & transfer limits');note.setObjectName('transfer_meta');guide.addWidget(note)
        config=downloads.settings();guide.addWidget(QLabel('Default download folder'))
        self.destination=QLineEdit(config['destination']);self.destination.setAccessibleName('Default download folder');self.destination.setMinimumWidth(0)
        self.destination.setToolTip(config['destination']);self.destination.setCursorPosition(0);self.destination.textChanged.connect(self.destination.setToolTip)
        browse=QPushButton('Browse…');browse.clicked.connect(self.choose_destination);browse.setMaximumWidth(112)
        folder_row=QHBoxLayout();folder_row.setSpacing(12);folder_row.addWidget(self.destination,1);folder_row.addWidget(browse);guide.addLayout(folder_row)
        from app.ui.components.rate_limit import RateLimitPicker
        limits=QGridLayout();self.down_limit=RateLimitPicker();self.up_limit=RateLimitPicker()
        for col,(label,control,key) in enumerate([('Download limit',self.down_limit,'download_limit_kib'),('Upload limit',self.up_limit,'upload_limit_kib')]):
            limits.addWidget(QLabel(label),0,col);control.setValue(config[key]);control.setAccessibleName(label);limits.addWidget(control,1,col)
        from app.ui.settings_events import settings_events
        settings_events().downloads_changed.connect(self._limits_saved)
        guide.addLayout(limits)
        save=QPushButton('Save preferences');save.clicked.connect(self.save_preferences);guide.addWidget(save)
        setup=QPushButton('Continue setup guide');setup.clicked.connect(lambda:open_setup(self));guide.addWidget(setup)
        settings=QPushButton('All download settings');settings.setProperty('quietAction',True);settings.clicked.connect(self.open_settings);guide.addWidget(settings);guide.addStretch()
        self.guide_scroll=QScrollArea();self.guide_scroll.setWidgetResizable(True);self.guide_scroll.setFrameShape(QFrame.NoFrame);self.guide_scroll.setMinimumWidth(320);self.guide_scroll.setMaximumWidth(480);self.guide_scroll.setWidget(self.guide)
        columns.addWidget(self.guide_scroll,1);box.addLayout(columns,1)
        controls=FlowLayout()
        for label,action in [('Pause','pause'),('Resume','resume'),('Stop','stop'),('Retry','retry'),('Choose files','files')]:
            button=QPushButton(label);button.setMinimumHeight(44);button.setCursor(Qt.PointingHandCursor)
            button.clicked.connect(lambda checked=False,command=action:self.action(command));controls.addWidget(button)
        more=QPushButton('More');more.setObjectName('downloads_more');self.more_button=more;more.setMinimumHeight(44);menu=QMenu(more)
        menu.addAction('Open downloads folder',lambda checked=False:self.open_folder(global_folder=True))
        menu.addAction('Open selected download folder',lambda checked=False:self.open_folder())
        menu.addAction('Remove queue entry — keep files',lambda:self.action('remove'))
        menu.addSeparator();menu.addAction('Move download files to Recycle Bin…',self.delete_files)
        more.setMenu(menu);controls.addWidget(more)
        refresh=QPushButton('Refresh');refresh.clicked.connect(lambda:monitor().check());controls.addWidget(refresh);box.addLayout(controls)
        move=QPushButton('Move completed to library');move.setMinimumHeight(44);move.clicked.connect(self.move_completed);controls.addWidget(move)
        self.status=QLabel('');self.status.setWordWrap(True);box.addWidget(self.status)
        for control in self.findChildren(QPushButton):
            control.setCursor(Qt.PointingHandCursor)
            if control.text():control.setIcon(transfer_icon(control.text()))
            if not control.accessibleName():control.setAccessibleName(control.text())
        self.table.viewport().setCursor(Qt.PointingHandCursor)
        self.guide_scroll.setAccessibleName('Download setup preferences')
        self.timer=QTimer(self);self.timer.setInterval(2500);self.timer.timeout.connect(self.refresh)
        monitor().status.connect(self.updated);self.refresh_home_style();self.refresh()

    def refresh_home_style(self):
        from app.ui.transfer_style import qss
        from app.ui.home_style import px
        self.setProperty('animevaultOwnScaledStyle',True)
        style=qss('downloads_page')+f'QPushButton#downloads_more {{padding-left:{px(12)}px;padding-right:{px(30)}px;}}'
        if self.styleSheet()!=style:self.setStyleSheet(style)
        self.more_button.setMinimumWidth(px(124))
        from app.ui.manga_pages import active
        self.table.verticalHeader().setDefaultSectionSize(px(124 if active() else 100))
        from app.ui.manga_workflows import finish
        finish(self)
        for control in self.findChildren(QPushButton):
            if control.text():control.setIcon(transfer_icon(control.text()))
        for menu in self.findChildren(QMenu):
            for action in menu.actions():
                if not action.isSeparator():action.setIcon(transfer_icon(action.text()))
    def choose_destination(self):
        path=QFileDialog.getExistingDirectory(self,'Default download folder',self.destination.text())
        if path:self.destination.setText(path)
    def save_preferences(self):
        try:values=dict(destination=self.destination.text(),download_limit_kib=self.down_limit.value(),upload_limit_kib=self.up_limit.value())
        except ValueError as error:self.status.setText(str(error));return
        def saved(config):
            from app.ui.settings_events import settings_events
            settings_events().downloads_changed.emit(config)
            self.status.setText('Speed limits saved and applied to active downloads.')
        start(self,lambda:downloads.save_settings(values),saved)
    def _limits_saved(self,config):
        self.down_limit.setValue(config['download_limit_kib']);self.up_limit.setValue(config['upload_limit_kib'])
    def bulk(self,command):
        identifiers=[item['id'] for item in self.visible_items() if command=='pause' or download_queue.status(item) in ('Completed','Seeding')]
        if command=='clear_completed' and QMessageBox.question(self,'Clear completed queue entries?',f'Remove {len(identifiers)} completed queue records? All downloaded files and library history will be kept.',QMessageBox.Yes|QMessageBox.No,QMessageBox.No)!=QMessageBox.Yes:return
        start(self,lambda:download_queue.bulk_action(command,identifiers,cancelled=lambda:bool(getattr(self,'_apply_worker',None) and self._apply_worker.isInterruptionRequested())),lambda message:(self.status.setText(message),self.refresh(),monitor().check()))
    def row_action(self,row,number,point):
        if not 0<=row<len(self.model.rows):return
        self.table.selectRow(row)
        if number==0:
            state=download_queue.status(self.model.rows[row])
            if state in ('Completed','Seeding'):self.open_folder()
            else:self.action('resume' if state in ('Paused','Stopped') else 'retry' if state=='Failed' else 'pause')
        elif number==1:self.action('files')
        else:self.row_menu(point)
    def row_menu(self,point):
        index=self.table.indexAt(point)
        if index.isValid():self.table.selectRow(index.row())
        item=self.selected()
        if item is None:return
        identifier=item['id']
        menu=QMenu(self)
        for label,command in [('Pause','pause'),('Resume','resume'),('Stop','stop'),('Retry','retry'),('Choose files','files'),('Remove queue entry — keep files','remove')]:menu.addAction(label,lambda checked=False,c=command:self.action(c,identifier))
        menu.addAction('Open download folder',lambda:self.open_folder(identifier));menu.addAction('Move files to Recycle Bin…',lambda:self.delete_files(identifier))
        for action in menu.actions():action.setIcon(transfer_icon(action.text()))
        menu.exec_(self.table.viewport().mapToGlobal(point))
    def move_completed(self,checked=False,*,identifier=None):
        from app.core import download_library
        from app.ui.dialogs.download_library_move import DownloadLibraryMove
        include_adult=self._adult_visible
        start(self,lambda:download_library.preview(include_adult=include_adult,only_job_id=identifier,refresh=True),lambda plan:navigate(DownloadLibraryMove(plan,self),lambda _:self.refresh()))

    def apply_preferences(self):
        from app.core.adult_content import is_adult_unlocked
        visible=is_adult_unlocked()
        if visible!=self._adult_visible:
            self._adult_visible=visible
            self.render()

    def visible_items(self):
        return self.items if self._adult_visible else [item for item in self.items if not item.get('is_adult')]

    def showEvent(self,event): super().showEvent(event);self.apply_preferences();self.timer.start();self.refresh()
    def hideEvent(self,event): self.timer.stop();super().hideEvent(event)
    def open_settings(self):
        host=self.window()
        if hasattr(host,'settings_page'):
            host.settings_page.tabs.setCurrentIndex(4);host._on_nav_clicked(4)
    def add(self):
        records=db.get_all_franchises();titles=[r['display_title'] for r in records]
        if not records:self.status.setText('Add an anime to the library first.');return
        from app.ui.manga_pages import active
        if active():
            from PyQt5.QtWidgets import QDialog
            dialog=QDialog(self);dialog.setWindowTitle('Add download');box=QVBoxLayout(dialog)
            box.addWidget(QLabel('Choose the library anime for this download'))
            anime=QComboBox();anime.addItems(titles);anime.setMinimumWidth(480);box.addWidget(anime)
            actions=QHBoxLayout();cancel=QPushButton('Cancel');cancel.clicked.connect(dialog.reject);actions.addWidget(cancel);actions.addStretch()
            confirm=QPushButton('Continue');confirm.setProperty('accent',True);confirm.clicked.connect(dialog.accept);actions.addWidget(confirm);box.addLayout(actions)
            from app.ui.manga_style import controls_qss
            dialog.setStyleSheet(controls_qss())
            if dialog.exec_()==QDialog.Accepted:open_downloads(self,records[anime.currentIndex()]['id'])
            dialog.deleteLater();return
        title,ok=QInputDialog.getItem(self,'Add download','Anime',titles,0,False)
        if ok:open_downloads(self,records[titles.index(title)]['id'])
    def updated(self,message): self.status.setText(message);self.refresh()
    def refresh(self):
        if self._queue_worker:return
        worker=IOTask(download_queue.snapshot);self._queue_worker=worker;track(worker)
        worker.succeeded.connect(self.loaded);worker.failed.connect(self.status.setText);worker.finished.connect(self.finished);worker.start()
    def finished(self): self._queue_worker.deleteLater();self._queue_worker=None
    def loaded(self,items):
        if getattr(self,'_queue_loaded',False) and self.items==items:return
        self._queue_loaded=True;self.items=items;self.render()
    def render(self,*_):
        selected=self.selected();identifier=selected['id'] if selected else None
        filter_index=self.filter.currentIndex()
        allowed=[None,{'Queued','Downloading','Seeding'},{'Paused','Stopped'},{'Completed','Seeding'},{'Failed','Incomplete or missing files'}][filter_index]
        visible=self.visible_items()
        rows=[i for i in visible if allowed is None or download_queue.status(i) in allowed]
        if [i['id'] for i in rows]==[i['id'] for i in self.model.rows]:
            self.model.rows=rows
            if rows:self.model.dataChanged.emit(self.model.index(0,0),self.model.index(len(rows)-1,self.model.columnCount()-1))
        else:
            self.model.beginResetModel();self.model.rows=rows;self.model.endResetModel()
        for row,item in enumerate(self.model.rows):
            if item['id']==identifier:self.table.selectRow(row)
        self.empty.setVisible(not self.model.rows)
        counts=[len(visible),sum(download_queue.status(i) in ('Queued','Downloading','Seeding') for i in visible),sum(download_queue.status(i) in ('Paused','Stopped') for i in visible),sum(download_queue.status(i) in ('Completed','Seeding') for i in visible),sum(download_queue.status(i) in ('Failed','Incomplete or missing files') for i in visible)]
        for n,(button,label) in enumerate(zip(self.filter_buttons,['All Transfers','Active','Paused / stopped','Completed','Incomplete or Missing'])):
            button.setText(f'{label}  {counts[n]}');button.setChecked(n==filter_index)
        self.summary.setText(f"↓ {format_rate(sum(i.get('download_rate') or 0 for i in visible))}   ↑ {format_rate(sum(i.get('upload_rate') or 0 for i in visible))}   ·   {len(visible)} saved transfers")
    def selected(self):
        rows=self.table.selectionModel().selectedRows()
        return self.model.rows[rows[0].row()] if rows else None
    def action(self,command,identifier=None):
        item=next((job for job in self.visible_items() if job['id']==identifier),None) if identifier else self.selected()
        if item is None:self.status.setText('Select a download first.');return
        identifier=item['id']
        if command=='retry' and item.get('indexed') and item.get('library_move_error'):
            self.move_completed(identifier=identifier)
            return
        if command=='files':
            if item.get('engine')!='builtin':self.status.setText('External client removed. Use Retry to add this torrent to Anime Vault, then choose its files.');return
            def show(entries):
                if entries:navigate(TorrentFilesDrawer(self,identifier,entries),lambda _:self.refresh())
                else:self.status.setText('Metadata is still loading. Retry Choose files shortly.')
            start(self,lambda:downloads.builtin_files(identifier),show);return
        if command=='retry' and item.get('engine')!='builtin':
            response=QMessageBox.question(self,'Retry with Anime Vault?',
                'Retry this same queue entry using Anime Vault? It will start downloading. Previous external-client files stay untouched in their old folder. If this torrent is running in another application, stop it there first.',
                QMessageBox.Yes|QMessageBox.No,QMessageBox.No)
            if response!=QMessageBox.Yes:return
        if command=='remove' and QMessageBox.question(self,'Remove queue entry?','Remove this transfer from the queue? Downloaded files and library history will be kept.',QMessageBox.Yes|QMessageBox.No,QMessageBox.No)!=QMessageBox.Yes:return
        start(self,lambda:download_queue.action(identifier,command),lambda message:(self.status.setText(message),self.refresh(),monitor().check()))
    def open_folder(self,identifier=None,*,global_folder=False):
        if isinstance(identifier,bool):identifier=None
        item=None
        if not global_folder:item=next((job for job in self.visible_items() if job['id']==identifier),None) if identifier else self.selected()
        candidates=[downloads.settings().get('destination')] if not item else []
        if item:
            # Open the directory containing the actual files, including older
            # packs that created an additional folder under the staging season.
            from os.path import commonpath
            parents=[str(path.parent) for entry in (item.get('verified_files') or [])
                     if (path:=Path(entry['path'])).is_file()]
            if not parents and item.get('destination'):
                from app.config import VIDEO_EXTENSIONS
                staging=Path(item['destination']).resolve()
                for entry in item.get('download_files') or []:
                    source=(staging/entry['name']).resolve()
                    if source.is_relative_to(staging) and source.suffix.lower() in VIDEO_EXTENSIONS and source.is_file():
                        parents.append(str(source.parent))
            try:
                if parents:candidates.append(commonpath(parents))
            except ValueError:pass  # Multiple drives cannot share a directory.
            candidates.extend((item.get('library_destination'),item.get('destination'),item.get('root')))
        path=next((Path(value) for value in candidates if value and Path(value).is_dir()),None)
        if path is None:
            self.status.setText('The download folder is missing or the drive is unavailable.');return
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.resolve()))):
            self.status.setText('Windows could not open the download folder: '+str(path))
    def delete_files(self,identifier=None):
        item=next((job for job in self.visible_items() if job['id']==identifier),None) if identifier else self.selected()
        if item is None:return
        if QMessageBox.question(self,'Move downloaded files to Recycle Bin?',f"Move files in {item['root']} to the Recycle Bin? Library history and the queue record are kept. This is separate from removing an entry. Space is reclaimed after emptying the Recycle Bin.",QMessageBox.Yes|QMessageBox.No,QMessageBox.No)!=QMessageBox.Yes:return
        start(self,lambda:download_queue.recycle_files(item['id']),lambda message:(self.status.setText(message),self.refresh(),monitor().changed.emit()))
