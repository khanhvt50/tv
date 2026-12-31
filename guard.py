"""Validate the last release and publish a checked refresh as one Git commit."""
from pathlib import Path
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
import update
import logos

ROOT = Path(__file__).resolve().parent
OUTPUT = ('listtv.m3u','epg.xml','status.json')


def read_snapshot(directory):
    playlist=(directory/'listtv.m3u').read_text(encoding='utf-8')
    rows=list(update.entries(playlist))
    state=json.loads((directory/'status.json').read_text(encoding='utf-8'))
    doc=ET.parse(directory/'epg.xml')
    ids={a['tvg-id'] for a,_,_ in rows}
    if (not playlist.startswith('#EXTM3U ') or update.EPG_URL not in playlist.splitlines()[0]
            or not ids or len(rows)!=len(ids) or len(rows)!=len({u for _,_,u in rows})
            or len(playlist.splitlines())!=2*len(rows)+1):
        raise ValueError('Danh sách không hợp lệ')
    groups={'VN':set(),'QT':set()}
    images={}
    for attrs,_,url in rows:
        key=attrs['tvg-id']
        rec=state['channels'][key]
        if rec.get('failures') or rec.get('source')!=update.fingerprint(url) or not rec.get('marker'):
            raise ValueError('Thiếu kết quả kiểm tra video')
        if state.get('verification')=='two_samples':
            item=rec['history'][rec['source']]
            proof=item.get('verified',{})
            if (item.get('url')!=url or item.get('marker')!=rec['marker']
                    or proof.get('marker')!=rec['marker'] or not proof.get('prior_marker')
                    or proof['marker']==proof['prior_marker']):
                raise ValueError('Thiếu hai mẫu video khác nhau')
            if rec.get('access')=='live':
                if (item.get('outcome')!='live' or not item['samples'][-1][1]
                        or not proof.get('video') or not proof.get('prior_video')
                        or proof['prior_video']==proof['video']
                        or proof.get('observed_by')!='actions' or proof['checked']!=item['samples'][-1][0]):
                    raise ValueError('Thiếu kết quả phát từ lần chạy này')
            elif (rec.get('access')!='retained' or proof.get('observed_by')!='independent'
                  or proof.get('key')!=key
                  or not item['samples'][-1][0]-update.VN_PROOF_TTL<=proof.get('prior_checked',0)
                  <proof['checked']<=item['samples'][-1][0]):
                raise ValueError('Kết quả kiểm tra tại Việt Nam đã hết hạn')
        if rec.get('access')=='retained':
            evidence=rec['history'][rec['source']]
            if ('tvg-chno' not in attrs or not update.can_retain(key,url,evidence)
                    or rec['marker']!=evidence['marker'] or rec['last_verified']!=evidence['verified']['checked']
                    or evidence['samples'][-1][1]!=0):
                raise ValueError('Chưa xác minh được nguồn bị từ chối truy cập')
        groups['VN' if 'tvg-chno' in attrs else 'QT'].add(key)
        images[key]=attrs['tvg-logo']
        if images[key].startswith(logos.LOCAL):
            name=logos.path_for(key)
            path=directory/'logos'/name
            if (images[key]!=logos.LOCAL+name or not path.is_file()
                    or update.hashlib.sha256(path.read_bytes()).hexdigest()!=state['logo_cache'][key]['sha256']):
                raise ValueError('Ảnh không khớp mã kênh')
        elif 'logo_cache' in state and images[key]!=logos.DEFAULT:
            raise ValueError('Logo chưa được lưu')
    guide={c.get('id'):c.find('icon').get('src') for c in doc.findall('channel')}
    if (not groups['VN']<=guide.keys() or not guide.keys()<=ids or len(guide)!=len(doc.findall('channel'))
            or any(guide[k]!=images[k] for k in guide)):
        raise ValueError('Danh sách và EPG không khớp')
    last={}
    for p in doc.findall('programme'):
        key=p.get('channel')
        start,stop=update.stamp(p.get('start')),update.stamp(p.get('stop'))
        if key not in guide or start>=stop or not p.findtext('title') or last.get(key,start)>start:
            raise ValueError('Chương trình không hợp lệ')
        last[key]=stop
    if not last:
        raise ValueError('Thiếu dữ liệu lịch')
    if 'published' in state and state['published']!=len(ids):
        raise ValueError('Thiếu kênh trong bản đã lưu')
    return groups


def guard_groups(old, current, status):
    for label,before in old.items():
        # A deliberate removal of a URL already rejected in Vietnam isn't a runner outage.
        missing={k for k in before-current[label] if status.get(k,{}).get('access')!='excluded_vn'}
        denied=sum(bool(status.get(k,{}).get('denied')) for k in missing)
        if len(missing)>=4 and (len(missing)*4>=len(before) or denied*6>=len(before)):
            raise RuntimeError(f'{label} thiếu {len(missing)}/{len(before)} kênh, {denied} bị từ chối truy cập')


def copy_release(source,destination):
    for file in OUTPUT:
        shutil.copyfile(source/file,destination/file)
    if (source/'logos').is_dir():
        shutil.copytree(source/'logos',destination/'logos',dirs_exist_ok=True)


def normalize_groups(root):
    # Older releases stored genre names. A recovery must still use the current two groups.
    path=root/'listtv.m3u'
    old=path.read_text()
    def replace(match):
        line=match[0]
        group='VN' if ' tvg-chno="' in line else 'QT'
        return re.sub(r'group-title="[^"]*"',f'group-title="{group}"',line)
    new=re.sub(r'^#EXTINF:.*$',replace,old,flags=re.M)
    if old!=new:
        path.write_text(new,encoding='utf-8')


def recover(root):
    """Find a coherent prior release if the checked-out files are incomplete or corrupt."""
    try:
        read_snapshot(root)
        normalize_groups(root)
        return False
    except (ValueError,KeyError,OSError,ET.ParseError,TypeError,AttributeError,IndexError):
        pass
    def git(*args):
        return subprocess.check_output(['git','-C',str(root),*args],stderr=subprocess.DEVNULL)
    commits=git('log','-n','8','--format=%H','--',*OUTPUT).decode().splitlines()
    for rev in commits:
        try:
            with tempfile.TemporaryDirectory() as tmp:
                directory=Path(tmp)
                for file in OUTPUT:
                    (directory/file).write_bytes(git('show',rev+':'+file))
                cache=json.loads((directory/'status.json').read_text()).get('logo_cache',{})
                if cache:
                    (directory/'logos').mkdir()
                    for key in cache:
                        name=logos.path_for(key)
                        (directory/'logos'/name).write_bytes(git('show',rev+':logos/'+name))
                read_snapshot(directory)
                normalize_groups(directory)
                copy_release(directory,root)
                print('::warning::Đã khôi phục bản hợp lệ',rev[:10])
                return True
        except (ValueError,KeyError,OSError,ET.ParseError,TypeError,AttributeError,IndexError,subprocess.CalledProcessError):
            continue
    raise RuntimeError('Không tìm thấy bản hợp lệ trong lịch sử Git')


def run(root):
    previous=read_snapshot(root)
    with tempfile.TemporaryDirectory() as tmp:
        work=Path(tmp)
        copy_release(root,work)
        shutil.copyfile(root/'international.json',work/'international.json')
        original=update.HERE
        update.HERE=work
        try:
            try:
                args=update.collect()
                vn,status,extra,_,en,_,_=args
                guard_groups(previous,{'VN':set(vn),'QT':set(extra)|set(en)},status)
                update.produce(*args)
                read_snapshot(work)
            except (RuntimeError,ValueError,ET.ParseError) as error:
                print('::warning::Bảo toàn bản gần nhất, tự kiểm tra lại vào kỳ sau.',str(error))
                return False
            copy_release(work,root)
        finally:
            update.HERE=original
    return True


if __name__=='__main__':
    if sys.argv[1]=='prepare':
        recover(ROOT)
    elif sys.argv[1]=='refresh':
        ok=run(ROOT)
        report=json.loads((ROOT/'status.json').read_text())
        if os.getenv('GITHUB_STEP_SUMMARY'):
            with open(os.environ['GITHUB_STEP_SUMMARY'],'a') as out:
                out.write('### Truyền hình trực tuyến\n')
                out.write('Đã kiểm tra và cập nhật.\n' if ok else 'Đang giữ bản tốt gần nhất do lỗi diện rộng.\n')
                retained=report.get('retained',[])
                if ok:
                    out.write(f"\n{len(retained)} kênh đã xác nhận bằng hai mẫu tại Việt Nam trong 24 giờ qua.\n")
                out.write(f"\n{report.get('published',len(list(update.entries((ROOT/'listtv.m3u').read_text()))))} kênh, "
                          f"{len(report.get('generic_logo',[]))} kênh dùng biểu tượng TV.\n")
    else:
        raise SystemExit('Thiếu bước kiểm tra')
