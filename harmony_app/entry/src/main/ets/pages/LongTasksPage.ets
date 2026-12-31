import { EchoRepository } from '../data/EchoRepository';
import { ApiError, LongTask, LongTaskAction, LongTaskMaterial, LongTaskMaterialInput, LongTaskStatus } from '../model/ApiModels';

const PRIMARY = '#6750A4';
const INK = '#262331';
const MUTED = '#635D72';
const SURFACE = '#F2EDF7';

function emptyMaterials(): LongTaskMaterialInput[] {
  return [{ title: '', text: '' }, { title: '', text: '' }, { title: '', text: '' }];
}

function isActive(status: LongTaskStatus): boolean {
  return status === 'queued' || status === 'running' || status === 'pausing';
}

function statusLabel(status?: LongTaskStatus): string {
  switch (status) {
    case 'queued': return '排队中';
    case 'running': return '进行中';
    case 'pausing': return '正在暂停';
    case 'paused': return '已暂停';
    case 'completed': return '已完成';
    case 'cancelled': return '已取消';
    case 'blocked': return '暂时受阻';
    case 'expired': return '已过期';
    default: return '状态未知';
  }
}

function canControl(task: LongTask, action: LongTaskAction): boolean {
  switch (action) {
    case 'pause': return task.status === 'queued' || task.status === 'running';
    case 'exclude': return (task.status === 'pausing' || task.status === 'paused') &&
      task.materials.filter((material: LongTaskMaterial) => material.included).length > 1;
    case 'resume': return task.status === 'paused' || task.status === 'blocked';
    case 'cancel': return isActive(task.status) || task.status === 'paused' || task.status === 'blocked';
    default: return false;
  }
}

@Component
export struct LongTasksPage {
  repository?: EchoRepository;
  onBack: () => void = () => {};
  onBackHandler: (handler?: () => void) => void = () => {};
  @State private screen: string = 'list';
  @State private tasks: LongTask[] = [];
  @State private selected?: LongTask = undefined;
  @State private goal: string = '';
  @State private drafts: LongTaskMaterialInput[] = emptyMaterials();
  @State private notify: boolean = false;
  @State private loading: boolean = false;
  @State private writing: boolean = false;
  @State private readError: string = '';
  @State private writeError: string = '';
  @State private creationUncertain: boolean = false;
  private pollTimer?: number;
  private readPending: boolean = false;
  private readVersion: number = 0;
  private disposed: boolean = false;

  aboutToAppear(): void {
    this.onBackHandler(() => this.back());
    void this.refresh(true);
    this.pollTimer = setInterval(() => {
      if ((this.screen === 'detail' && this.selected && isActive(this.selected.status)) ||
        (this.screen === 'list' && this.tasks.some((task: LongTask) => isActive(task.status)))) {
        void this.refresh();
      }
    }, 2000);
  }

  aboutToDisappear(): void {
    this.disposed = true;
    this.onBackHandler(undefined);
    if (this.pollTimer !== undefined) clearInterval(this.pollTimer);
  }

  private resetRead(): void {
    this.readVersion++;
    this.readPending = false;
    this.loading = false;
    this.readError = '';
  }

  private back(): void {
    if (this.writing) return;
    if (this.screen === 'list') {
      this.onBack();
      return;
    }
    this.resetRead();
    this.screen = 'list';
    this.selected = undefined;
    this.writeError = '';
    void this.refresh(true);
  }

  private showCreate(): void {
    this.resetRead();
    this.screen = 'create';
    this.writeError = '';
  }

  private showDetail(task: LongTask): void {
    this.resetRead();
    this.selected = task;
    this.screen = 'detail';
    this.writeError = '';
    void this.refresh(true);
  }

  private async refresh(showLoading: boolean = false): Promise<void> {
    if (this.disposed || !this.repository || this.readPending || this.writing || this.screen === 'create') return;
    const taskId = this.selected?.task_id;
    if (this.screen === 'detail' && !taskId) return;
    const version = ++this.readVersion;
    this.readPending = true;
    this.loading = showLoading;
    try {
      if (taskId) {
        const task = await this.repository.getLongTask(taskId);
        if (this.disposed || version !== this.readVersion) return;
        this.applyTask(task);
      } else {
        const tasks = await this.repository.listLongTasks();
        if (this.disposed || version !== this.readVersion) return;
        this.tasks = tasks;
        this.creationUncertain = false;
      }
      this.readError = '';
    } catch (error) {
      if (this.disposed || version !== this.readVersion) return;
      if (error instanceof ApiError && (error.status === 403 || error.status === 404)) {
        this.selected = undefined;
        this.tasks = taskId ? this.tasks.filter((task: LongTask) => task.task_id !== taskId) : [];
      }
      this.readError = this.describeRequestError(error, '暂时无法更新任务，点击刷新重试。');
    } finally {
      if (!this.disposed && version === this.readVersion) {
        this.readPending = false;
        this.loading = false;
      }
    }
  }

  private applyTask(task: LongTask): void {
    this.selected = task;
    this.tasks = [task, ...this.tasks.filter((entry: LongTask) => entry.task_id !== task.task_id)];
  }

  private editMaterial(slot: number, value: string, isTitle: boolean): void {
    this.drafts = this.drafts.map((material: LongTaskMaterialInput, index: number): LongTaskMaterialInput => {
      if (slot !== index) return material;
      return isTitle ? { title: value, text: material.text } : { title: material.title, text: value };
    });
  }

  private async submitTask(): Promise<void> {
    if (!this.repository || this.writing || this.creationUncertain) return;
    const goal = this.goal.trim();
    const materials = this.drafts.map((material: LongTaskMaterialInput): LongTaskMaterialInput =>
      ({ title: material.title.trim(), text: material.text.trim() }));
    if (!goal || materials.some((material: LongTaskMaterialInput) => !material.title || !material.text)) {
      this.writeError = '请填写任务目标和三份材料的标题与正文。';
      return;
    }
    this.writing = true;
    this.writeError = '';
    try {
      const task = await this.repository.createLongTask(goal, materials, this.notify);
      if (this.disposed) return;
      this.goal = '';
      this.drafts = emptyMaterials();
      this.notify = false;
      this.applyTask(task);
      this.screen = 'detail';
    } catch (error) {
      if (this.disposed) return;
      this.creationUncertain = !(error instanceof ApiError) || error.status >= 500;
      this.writeError = this.describeRequestError(error,
        this.creationUncertain ? '未能确认任务是否已创建，请先返回列表核对。' : '任务创建失败，请检查输入后重试。');
    } finally {
      if (!this.disposed) this.writing = false;
    }
  }

  private async control(action: LongTaskAction, materialId?: string): Promise<void> {
    const task = this.selected;
    if (!this.repository || !task || this.writing || this.loading || this.readError || !canControl(task, action)) return;
    if (action === 'exclude' && !task.materials.some((material: LongTaskMaterial) =>
      material.material_id === materialId && material.included)) return;
    this.resetRead();
    this.writing = true;
    this.writeError = '';
    try {
      const result = await this.repository.controlLongTask(task.task_id, action, materialId);
      if (!this.disposed) this.applyTask(result);
    } catch (error) {
      if (this.disposed) return;
      this.writeError = this.describeRequestError(error, '未能确认操作结果，正在重新核对任务状态。');
    } finally {
      if (!this.disposed) this.writing = false;
    }
    if (this.writeError) await this.refresh(true);
  }

  private canControlSelected(action: LongTaskAction): boolean {
    return this.selected !== undefined && canControl(this.selected, action);
  }

  private confirmCancel(): void {
    this.getUIContext().showAlertDialog({
      title: '取消任务？',
      message: '取消后会停止后续步骤，任务记录仍可查看。',
      primaryButton: { value: '返回', action: () => {} },
      secondaryButton: { value: '取消任务', action: () => void this.control('cancel') }
    });
  }

  private confirmExclude(material: LongTaskMaterial): void {
    this.getUIContext().showAlertDialog({
      title: '排除材料？',
      message: `排除「${material.title}」后，继续任务时将使用剩余材料。`,
      primaryButton: { value: '返回', action: () => {} },
      secondaryButton: { value: '排除', action: () => void this.control('exclude', material.material_id) }
    });
  }

  private describeRequestError(error: Object, fallback: string): string {
    if (!(error instanceof ApiError)) return fallback;
    switch (error.status) {
      case 401: return '登录已失效，请重新登录。';
      case 403: return '当前账号无权访问此任务。';
      case 404: return '任务或关联会话已不可用。';
      case 409: return '任务状态已变化，请核对最新状态。';
      case 422: return '任务内容不符合要求，请检查输入。';
      case 503: return '长期任务服务暂不可用。';
      default: return fallback;
    }
  }

  private updatedLabel(value: string): string {
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return value;
    const time = `${String(date.getHours()).padStart(2, '0')}:${String(date.getMinutes()).padStart(2, '0')}`;
    return `${date.getMonth() + 1}月${date.getDate()}日 ${time}`;
  }

  @Builder
  private header(): void {
    Row({ space: 10 }) {
      Button() {
        Image($r('app.media.arrow_back_outline')).width(24).height(24).fillColor(INK)
      }
      .width(44).height(44).backgroundColor(Color.Transparent)
      .accessibilityText('返回').enabled(!this.writing).onClick(() => this.back())
      Text(this.screen === 'create' ? '新建长期任务' : '长期任务')
        .fontSize(22).fontWeight(FontWeight.Bold).fontColor(INK).layoutWeight(1)
      if (this.screen !== 'create') {
        Button('刷新', { type: ButtonType.Normal }).height(42).borderRadius(12)
          .fontColor(PRIMARY).backgroundColor(SURFACE)
          .enabled(!this.loading && !this.writing && (this.screen === 'list' || this.selected !== undefined))
          .onClick(() => {
            this.writeError = '';
            void this.refresh(true);
          })
      }
    }.width('100%').padding({ left: 8, right: 16, top: 6, bottom: 6 })
  }

  @Builder
  private statusBadge(status?: LongTaskStatus): void {
    Text(statusLabel(status ?? this.selected?.status)).fontSize(13).fontWeight(FontWeight.Medium).fontColor(PRIMARY)
      .padding({ left: 10, right: 10, top: 5, bottom: 5 }).backgroundColor(SURFACE).borderRadius(12)
  }

  @Builder
  private taskCard(task: LongTask): void {
    Column({ space: 8 }) {
      Row({ space: 8 }) {
        Text(task.goal).fontSize(17).fontWeight(FontWeight.Medium).fontColor(INK).layoutWeight(1)
          .maxLines(2).textOverflow({ overflow: TextOverflow.Ellipsis })
        this.statusBadge(task.status)
      }.width('100%').alignItems(VerticalAlign.Top)
      Row({ space: 8 }) {
        Text(`已读材料 ${task.progress.completed}/${task.progress.total}`).fontSize(13).fontColor(MUTED).layoutWeight(1)
        Text(`更新于 ${this.updatedLabel(task.updated_at)}`).fontSize(12).fontColor(MUTED)
        Image($r('app.media.chevron_right_outline')).width(18).height(18).fillColor(MUTED)
      }.width('100%')
    }.alignItems(HorizontalAlign.Start).padding(14).width('100%').backgroundColor(Color.White).borderRadius(14)
      .onClick(() => this.showDetail(task))
  }

  @Builder
  private list(): void {
    Button('新建长期任务').width('100%').height(46).backgroundColor(PRIMARY).onClick(() => this.showCreate())
    if (this.loading && this.tasks.length === 0) {
      Text('正在加载…').fontSize(14).fontColor(MUTED).padding(16)
    } else if (this.tasks.length === 0 && !this.readError) {
      Text('还没有长期任务').fontSize(17).fontColor(INK)
    }
    ForEach(this.tasks, (task: LongTask) => {
      this.taskCard(task)
    }, (task: LongTask) => `${task.task_id}:${task.status}:${task.updated_at}:${task.progress.completed}/${task.progress.total}`)
    Column({ space: 8 }) {
      Text('也可以在聊天里发起').fontSize(15).fontWeight(FontWeight.Medium).fontColor(INK)
      Text('复制下面的示例到聊天框，替换标题和摘要后合在一条消息里发送。')
        .fontSize(14).fontColor(MUTED).lineHeight(22)
      Text('比较这三篇论文的研究动机，整理好告诉我。\n[A] 第一篇标题\n第一篇摘要\n[B] 第二篇标题\n第二篇摘要\n[C] 第三篇标题\n第三篇摘要')
        .fontSize(14).fontColor(INK).lineHeight(22).width('100%').copyOption(CopyOptions.LocalDevice)
    }.alignItems(HorizontalAlign.Start).padding(14).width('100%').backgroundColor(SURFACE).borderRadius(14)
  }

  @Builder
  private materialFields(index: number): void {
    Column({ space: 8 }) {
      Text(`材料 ${index + 1}`).fontSize(16).fontWeight(FontWeight.Medium).fontColor(INK)
      TextInput({ placeholder: '材料标题', text: this.drafts[index].title })
        .maxLength(200).fontSize(15).backgroundColor(SURFACE).enabled(!this.writing)
        .accessibilityText(`材料 ${index + 1} 标题`).onChange((value: string) => this.editMaterial(index, value, true))
      TextArea({ placeholder: '粘贴材料正文', text: this.drafts[index].text })
        .maxLength(12000).height(106).fontSize(15).backgroundColor(SURFACE).borderRadius(12).enabled(!this.writing)
        .accessibilityText(`材料 ${index + 1} 正文`).onChange((value: string) => this.editMaterial(index, value, false))
    }.alignItems(HorizontalAlign.Start).padding(14).width('100%').backgroundColor(Color.White).borderRadius(14)
  }

  @Builder
  private createForm(): void {
    Column({ space: 8 }) {
      Text('任务目标').fontSize(17).fontWeight(FontWeight.Medium).fontColor(INK)
      TextArea({ placeholder: '例如：比较这三篇论文的研究动机，整理它们的异同。', text: this.goal })
        .maxLength(500).height(94).fontSize(15).backgroundColor(SURFACE).borderRadius(12).enabled(!this.writing)
        .accessibilityText('任务目标').onChange((value: string) => this.goal = value)
    }.alignItems(HorizontalAlign.Start).padding(14).width('100%').backgroundColor(Color.White).borderRadius(14)
    Text('请粘贴三份你有权交给 Echo 阅读的文本。').fontSize(14).fontColor(MUTED).width('100%')
    this.materialFields(0)
    this.materialFields(1)
    this.materialFields(2)
    Row({ space: 10 }) {
      Text('完成时在聊天提醒我').fontSize(16).fontColor(INK).layoutWeight(1)
      Toggle({ type: ToggleType.Switch, isOn: this.notify }).selectedColor(PRIMARY).enabled(!this.writing)
        .accessibilityText('完成时在聊天提醒我').onChange((enabled: boolean) => this.notify = enabled)
    }.width('100%').padding(14).backgroundColor(Color.White).borderRadius(14)
    if (this.writeError) {
      Text(this.writeError).fontSize(14).fontColor('#9A3441').width('100%')
    }
    if (this.creationUncertain) {
      Button('返回列表核对').width('100%').height(46).backgroundColor(PRIMARY).onClick(() => this.back())
    } else {
      Button(this.writing ? '正在创建…' : '创建任务').width('100%').height(46).backgroundColor(PRIMARY)
        .enabled(!this.writing).onClick(() => void this.submitTask())
    }
  }

  @Builder
  private materialRow(material: LongTaskMaterial): void {
    Row({ space: 8 }) {
      Column({ space: 4 }) {
        Text(material.title).fontSize(15).fontColor(INK).width('100%')
        Text(material.included ? '纳入任务' : '已排除').fontSize(13).fontColor(MUTED).width('100%')
      }.layoutWeight(1).alignItems(HorizontalAlign.Start)
      if (this.canControlSelected('exclude') && material.included) {
        Button('排除', { type: ButtonType.Normal }).height(40).borderRadius(12).backgroundColor(SURFACE).fontColor(PRIMARY)
          .enabled(!this.writing && !this.loading && !this.readError).onClick(() => this.confirmExclude(material))
      }
    }.width('100%')
  }

  @Builder
  private detail(): void {
    if (this.selected) {
      Column({ space: 10 }) {
        Row({ space: 8 }) {
          Text(`更新于 ${this.updatedLabel(this.selected.updated_at)}`).fontSize(13).fontColor(MUTED).layoutWeight(1)
          this.statusBadge()
        }.width('100%')
        Text(this.selected.goal).fontSize(20).fontWeight(FontWeight.Medium).fontColor(INK).width('100%')
        Text(`已读材料 ${this.selected.progress.completed}/${this.selected.progress.total}`)
          .fontSize(14).fontColor(MUTED).width('100%')
        if (this.selected.progress.total > 0) {
          Progress({ value: this.selected.progress.completed, total: this.selected.progress.total, type: ProgressType.Linear })
            .width('100%').color(PRIMARY).backgroundColor(SURFACE)
        }
        Text(this.selected.notify_on_completion ? '完成时将在聊天提醒' : '完成时只在任务详情显示结果')
          .fontSize(13).fontColor(MUTED).width('100%')
        if (this.selected.status === 'pausing') {
          Text('正在等待已启动的步骤停止推进。').fontSize(14).fontColor(MUTED).width('100%')
        }
        if (this.canControlSelected('cancel')) {
          Row({ space: 8 }) {
            if (this.canControlSelected('pause')) {
              Button('暂停').height(44).backgroundColor(PRIMARY)
                .enabled(!this.writing && !this.loading && !this.readError).onClick(() => void this.control('pause'))
            }
            if (this.canControlSelected('resume')) {
              Button('继续').height(44).backgroundColor(PRIMARY)
                .enabled(!this.writing && !this.loading && !this.readError).onClick(() => void this.control('resume'))
            }
            Button('取消任务').height(44).fontColor('#9A3441').backgroundColor('#FFF0F0')
              .enabled(!this.writing && !this.loading && !this.readError).onClick(() => this.confirmCancel())
          }.width('100%')
        }
        if (this.writing) {
          Text('正在提交操作…').fontSize(13).fontColor(MUTED).width('100%')
        }
      }.alignItems(HorizontalAlign.Start).padding(14).width('100%').backgroundColor(Color.White).borderRadius(14)
      Column({ space: 10 }) {
        Text('材料范围').fontSize(17).fontWeight(FontWeight.Medium).fontColor(INK).width('100%')
        ForEach(this.selected.materials, (material: LongTaskMaterial) => {
          this.materialRow(material)
        }, (material: LongTaskMaterial) => `${material.material_id}:${material.included}`)
      }.alignItems(HorizontalAlign.Start).padding(14).width('100%').backgroundColor(Color.White).borderRadius(14)
      if (this.selected.result) {
        Column({ space: 10 }) {
          Text('任务结果').fontSize(17).fontWeight(FontWeight.Medium).fontColor(INK)
          Text(this.selected.result).fontSize(15).fontColor(INK).lineHeight(23).width('100%').copyOption(CopyOptions.LocalDevice)
        }.alignItems(HorizontalAlign.Start).padding(14).width('100%').backgroundColor(Color.White).borderRadius(14)
      }
    }
  }

  build() {
    Column() {
      this.header()
      Scroll() {
        Column({ space: 12 }) {
          if (this.readError) {
            Text(this.readError).fontSize(14).fontColor('#9A3441').width('100%')
          }
          if (this.screen === 'create') {
            this.createForm()
          } else if (this.screen === 'list') {
            this.list()
          } else if (this.selected) {
            if (this.writeError) {
              Text(this.writeError).fontSize(14).fontColor('#9A3441').width('100%')
            }
            this.detail()
          }
        }.width('100%').alignItems(HorizontalAlign.Start).padding({ left: 16, right: 16, top: 8, bottom: 24 })
      }.width('100%').layoutWeight(1).align(Alignment.Top)
    }.width('100%').height('100%').backgroundColor('#FAF8FC')
  }
}
