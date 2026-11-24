"""Continue search discovery AND extraction using the saved run options."""
from pathlib import Path
import argparse
from finance_agent.runtime import setup
setup(Path(__file__).resolve().parent)


def prepare_new_configuration(root):
    """Explicit user opt-in: archive paused control metadata, retain all data/queues."""
    import shutil
    from datetime import datetime
    from finance_agent.core import Lock,dump
    from crawler_control import read
    root=Path(root).resolve();control=root/'.runtime/control'
    with Lock(control/'active'),Lock(control/'commands'),Lock(root):
        record=read(control/'run.json')
        if record and record.get('status') not in {'paused','failed','completed','finished','stopped','interrupted','new_configuration_requested'}:
            raise ValueError('当前采集状态不允许切换配置；先安全暂停，未改动旧断点')
        archive=control/'archive'/(datetime.now().strftime('%Y%m%d_%H%M%S_%f')+'_before_new_config')
        archive.mkdir(parents=True,exist_ok=False)
        for name in ('run.json','pause.json'):
            path=control/name
            if path.exists():
                shutil.copy2(path,archive/name)
                if (archive/name).read_bytes()!=path.read_bytes():raise ValueError('暂停控制备份读回不一致')
        dump(control/'run.json',{'status':'new_configuration_requested','previous_control_archive':str(archive),
             'new_config_explicitly_requested':True})
        request=control/'pause.json'
        if request.exists():request.unlink()
    return archive


def main(argv=None):
    parser=argparse.ArgumentParser(description='恢复暂停采集；--new-config显式切换新配置，保留原数据及队列')
    parser.add_argument('--new-config',action='store_true',help='显式按当前config开启新一轮；归档旧暂停描述，不清空数据、搜索断点或队列')
    args=parser.parse_args(argv)
    from crawler_control import read
    from simple_crawler import main as collect
    root=Path(__file__).resolve().parent
    if args.new_config:
        archive=prepare_new_configuration(root)
        print('已归档旧暂停描述：'+str(archive)+'；按当前config启动新一轮，旧数据及队列保留。',flush=True)
        return collect(['--config',str(root/'config.yaml')])
    record=read(root/'.runtime/control/run.json')
    config=Path(record.get('config_path',str(root/'config.yaml'))).resolve()
    if not config.is_relative_to(root):
        print('恢复配置路径超出项目，未启动采集');return 1
    print('恢复采集：继续已保存的搜索/目录及正文断点；不是仅处理队列的 --resume',flush=True)
    return collect(['--continue-paused','--config',str(config)])


if __name__=='__main__':raise SystemExit(main())
