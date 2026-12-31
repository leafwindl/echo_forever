import { EchoRepository } from '../data/EchoRepository';
import { ApiError, ChatConfirmation } from '../model/ApiModels';

@Component
export struct ConfirmationsPage {
  repository?: EchoRepository;
  onBack: () => void = () => {};
  @State private items: ChatConfirmation[] = [];
  @State private loading: boolean = false;
  @State private busyId: string = '';
  @State private notice: string = '';

  aboutToAppear(): void {
    void this.load();
  }

  private async load(): Promise<void> {
    if (!this.repository || this.loading || this.busyId) return;
    this.loading = true;
    try {
      this.items = await this.repository.listConfirmations();
    } catch (_) {
      this.items = [];
      this.notice = '暂时无法加载待确认操作，请刷新重试。';
    } finally {
      this.loading = false;
    }
  }

  private async decide(item: ChatConfirmation, confirm: boolean): Promise<void> {
    if (!this.repository || this.loading || this.busyId || item.status !== 'pending') return;
    this.busyId = item.confirmation_id;
    this.notice = '';
    try {
      const result = await this.repository.reviewConfirmation(item.confirmation_id, confirm);
      this.items = this.items.map((entry: ChatConfirmation) =>
        entry.confirmation_id === result.confirmation_id ? result : entry);
      this.notice = confirm
        ? (result.result_status === 'completed' ? '已执行指定操作。' : '执行未完成，请查看当前状态。')
        : '已拒绝，该操作不会执行。';
    } catch (error) {
      this.notice = error instanceof ApiError && error.status === 410
        ? '这项确认已过期。'
        : '本次操作未确认，请核对服务器状态。';
      this.items = [];
    } finally {
      this.busyId = '';
    }
    await this.load();
  }

  private label(item: ChatConfirmation): string {
    if (item.effect_type === 'schedule_create') return '创建提醒';
    if (item.effect_type === 'schedule_cancel') return '取消提醒';
    return item.tool_name;
  }

  private statusLabel(status: string): string {
    switch (status) {
      case 'pending': return '等待确认';
      case 'executing': return '执行中';
      case 'confirmed': return '已执行';
      case 'failed': return '执行未完成';
      case 'rejected': return '已拒绝';
      case 'expired': return '已过期';
      default: return '暂不可处理';
    }
  }

  @Builder
  private operation(item: ChatConfirmation): void {
    Column({ space: 10 }) {
      Row({ space: 8 }) {
        Text(this.label(item)).fontSize(17).fontWeight(FontWeight.Medium).layoutWeight(1)
        Text(this.statusLabel(item.status)).fontSize(13).fontColor('#635D72')
      }.width('100%')
      Text(JSON.stringify(item.arguments, undefined, 2)).fontSize(14).fontColor('#3C354B')
        .width('100%').wordBreak(WordBreak.BREAK_ALL)
      if (item.status === 'pending') {
        Row({ space: 10 }) {
          Button('拒绝').onClick(() => void this.decide(item, false))
            .enabled(!this.loading && !this.busyId)
          Button('确认执行').onClick(() => void this.decide(item, true))
            .enabled(!this.loading && !this.busyId)
        }.justifyContent(FlexAlign.End).width('100%')
      }
    }
    .alignItems(HorizontalAlign.Start).padding(14).width('100%')
    .backgroundColor('#FFFFFF').borderRadius(12)
  }

  build() {
    Column() {
      Row({ space: 12 }) {
        Button('返回').onClick(this.onBack)
        Text('待确认操作').fontSize(22).fontWeight(FontWeight.Bold).layoutWeight(1)
        Button('刷新').enabled(!this.loading && !this.busyId).onClick(() => {
          this.notice = '';
          void this.load();
        })
      }.padding(14).width('100%')
      if (this.notice) {
        Text(this.notice).fontColor('#635D72').padding(12).width('100%')
      }
      Scroll() {
        Column({ space: 12 }) {
          if (this.loading) {
            Text('正在加载…').padding(12)
          } else if (this.items.length === 0 && !this.notice) {
            Text('当前没有待确认操作。').padding(12)
          }
          ForEach(this.items, (item: ChatConfirmation) => {
            this.operation(item)
          }, (item: ChatConfirmation) => item.confirmation_id + ':' + item.status)
        }.width('100%').padding({ left: 14, right: 14, bottom: 20 })
      }.layoutWeight(1).width('100%').align(Alignment.Top)
    }.height('100%').width('100%').backgroundColor('#FAF8FC')
  }
}
