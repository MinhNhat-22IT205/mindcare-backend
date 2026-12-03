"""Generate editable, vector activity diagrams using only the Python standard library.

Run: python3 docs/chat-activity/generate.py
Then print report.html to PDF (A3 landscape, background graphics, no browser headers).
"""
from html import escape
from pathlib import Path

ROOT = Path(__file__).resolve().parent
W, H = 1440, 1040


class Diagram:
    def __init__(self, lanes):
        self.nodes, self.edges = [], []
        self.base = ['<rect width="1440" height="1040" fill="white"/>']
        for i, title in enumerate(lanes):
            x = i * 480
            self.base.append(f'<rect x="{x}" y="0" width="480" height="1040" fill="{["#f8fafc", "#f4faf7", "#f5f8fd"][i]}" stroke="#cbd5e1"/>')
            self.base.append(f'<rect x="{x}" y="0" width="480" height="56" fill="#163b32"/>')
            self.base.append(f'<text x="{x+240}" y="36" fill="white" text-anchor="middle" font-size="22" font-weight="700">{escape(title)}</text>')

    def text(self, x, y, label, size=19, color='#173b32', max_width=None):
        lines = label.split('\n')
        fit = f'data-max-width="{max_width}"' if max_width else ''
        return ''.join(f'<text x="{x}" y="{y+(i-(len(lines)-1)/2)*25}" text-anchor="middle" dominant-baseline="middle" font-size="{size}" fill="{color}" {fit}>{escape(line)}</text>' for i, line in enumerate(lines))

    def action(self, x, y, label, w=330, h=70, color='#e4f2eb'):
        self.nodes.append(f'<rect x="{x-w/2}" y="{y-h/2}" width="{w}" height="{h}" rx="14" fill="{color}" stroke="#477363" stroke-width="2"/>' + self.text(x, y, label, max_width=w-24))

    def decision(self, x, y, label, w=180, h=90):
        self.nodes.append(f'<path d="M{x} {y-h/2} L{x+w/2} {y} L{x} {y+h/2} L{x-w/2} {y} Z" fill="#fff4d6" stroke="#92712c" stroke-width="2"/>' + self.text(x, y, label, 17))

    def dot(self, x, y, final=False):
        self.nodes.append((f'<circle cx="{x}" cy="{y}" r="15" fill="white" stroke="#173b32" stroke-width="2"/>' if final else '') + f'<circle cx="{x}" cy="{y}" r="{10 if final else 12}" fill="#173b32"/>')

    def merge(self, x, y):
        self.nodes.append(f'<path d="M{x} {y-12} L{x+12} {y} L{x} {y+12} L{x-12} {y} Z" fill="white" stroke="#477363" stroke-width="2"/>')

    def edge(self, points, label='', at=None, dashed=False):
        d = 'M' + ' L'.join(f'{x} {y}' for x, y in points)
        self.edges.append(f'<path d="{d}" fill="none" stroke="#526676" stroke-width="2" marker-end="url(#arrow)" {"stroke-dasharray=\"6 5\"" if dashed else ""}/>')
        if label:
            x, y = at or points[len(points)//2]
            width = max(48, len(label)*10)
            self.edges.append(f'<rect x="{x-width/2}" y="{y-14}" width="{width}" height="28" rx="5" fill="white"/>' + self.text(x, y, label, 17, '#435466'))

    def note(self, x, y, label, w=390, h=100):
        self.nodes.append(f'<rect x="{x-w/2}" y="{y-h/2}" width="{w}" height="{h}" rx="8" fill="#fffdf4" stroke="#b8a774" stroke-dasharray="5 4"/>' + self.text(x, y, label, 17, max_width=w-24))

    def svg(self):
        return '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1440 1040" role="img"><defs><marker id="arrow" markerWidth="8" markerHeight="8" refX="7" refY="4" orient="auto"><path d="M0 0 L8 4 L0 8 Z" fill="#526676"/></marker></defs><g font-family="DejaVu Sans,Arial,sans-serif">' + ''.join(self.base+self.edges+self.nodes) + '</g></svg>'


pages = []
d = Diagram(['NGƯỜI DÙNG / FRONTEND', 'BACKEND DJANGO', 'MODEL ESCONV'])
d.dot(240, 95); d.action(240, 175, 'Nhập nội dung và bấm Gửi')
d.action(240, 290, 'Tạo client_message_id\nHiển thị tin đang gửi')
d.action(720, 290, 'Xác thực, kiểm tra chủ phiên\nValidate, rate limit, idempotency')
d.decision(720, 400, 'Lượt mới\nhợp lệ?')
d.action(240, 400, 'Hiện lỗi / dùng kết quả cũ\nLượt chưa rõ: đối soát (sơ đồ 02)', 380)
d.dot(240, 475, True)
d.action(720, 510, 'Mã hóa và lưu tin người dùng\nTrích đề xuất check-in')
d.decision(720, 620, 'Tín hiệu\nnguy hiểm?')
d.action(580, 735, 'Tạo alert chờ duyệt\nPhản hồi an toàn', 190, 80)
d.action(850, 735, 'Lịch sử phiên +\ndữ liệu có quyền', 190, 80)
d.action(1200, 735, 'Một lần sinh:\nstage, strategy, response')
d.action(1200, 845, 'Trả kết quả hoặc lỗi')
d.action(850, 845, 'Kiểm tra output\nvà quyền dữ liệu', 170, 70)
d.decision(710, 845, 'Đạt?', 70, 64)
d.action(575, 845, 'Mẫu dự phòng', 170, 64, '#fff4d6')
d.merge(710, 925)
d.action(710, 985, 'Mã hóa, lưu một câu trả lời', 365, 56)
d.action(240, 985, 'Nhận JSON; cập nhật hội thoại\nHiển thị trạng thái phản hồi', 350, 60)
d.dot(30, 985, True)
d.edge([(240,107),(240,140)]); d.edge([(240,210),(240,255)])
d.edge([(405,290),(555,290)], 'POST', (480,275)); d.edge([(720,325),(720,355)])
d.edge([(630,400),(430,400)], '[không]', (505,382)); d.edge([(240,435),(240,460)])
d.edge([(720,445),(720,475)], '[có]', (755,460)); d.edge([(720,545),(720,575)])
d.edge([(630,620),(580,620),(580,695)], '[có]', (580,655))
d.edge([(810,620),(850,620),(850,695)], '[không]', (864,655))
d.edge([(945,735),(1035,735)]); d.edge([(1200,770),(1200,810)])
d.edge([(1035,845),(935,845)]); d.edge([(765,845),(745,845)])
d.edge([(675,845),(660,845)], '[không]', (663,804))
d.edge([(710,877),(710,913)], '[có]', (748,895))
d.edge([(575,877),(575,925),(698,925)])
d.edge([(580,775),(490,775),(490,925),(698,925)])
d.edge([(710,937),(710,957)]); d.edge([(527,985),(415,985)]); d.edge([(65,985),(45,985)])
d.note(1200, 465, 'Quyền được kiểm tra lại trước / sau AI.\nThiếu dữ liệu không chặn chat.\nRAG và streaming thuộc phần mở rộng.', h=115)
pages.append(('01', 'Gửi tin nhắn và nhận phản hồi', d,
              'Nhánh an toàn không gọi model. Đầu ra lỗi hoặc không đạt được thay bằng mẫu dự phòng; không gọi model để sửa JSON.'))

d = Diagram(['FRONTEND', 'ĐỐI SOÁT / BACKEND', 'PHỤC HỒI / BACKEND'])
d.dot(240, 95); d.action(240,175,'Timeout, mất mạng hoặc tải lại trang')
d.action(240,285,'Khôi phục ID yêu cầu / phiên\nĐọc trạng thái đã lưu')
d.action(720,285,'Xác thực chủ phiên; khóa phiên\nTìm user message và assistant')
d.decision(720,410,'Trạng thái?',220,110)
d.action(240,410,'Áp dụng kết quả đã hoàn thành\nXóa tin tạm trùng và pending')
d.dot(240,485,True)
d.action(240,580,'Chưa có trên máy chủ\nHiện nút Gửi lại')
d.action(240,690,'Người dùng bấm Gửi lại\nGET lại, rồi POST cùng ID nếu thiếu')
d.action(720,690,'Idempotency bảo vệ lượt gửi\nTiếp tục sơ đồ 01')
d.dot(720,770,True)
d.action(720,555,'Còn thời gian chờ: trả pending\nPoll mỗi 4 giây khi có mạng',350,75)
d.action(1200,410,'Đã quá hạn: trả stale\nFE gửi POST recover')
d.action(1200,550,'Khóa phiên và đọc lại\nChỉ đóng lượt còn thiếu và quá hạn')
d.action(1200,690,'Lưu phản hồi gián đoạn\nGiữ nhánh an toàn nếu có alert')
d.action(1200,830,'Trả completed + kết quả đã lưu')
d.action(240,920,'Cập nhật UI; cho phép gửi tin mới')
d.dot(240,1000,True)
d.edge([(240,107),(240,140)]);d.edge([(240,210),(240,250)]);d.edge([(405,285),(555,285)],'GET',(480,268))
d.edge([(720,320),(720,355)])
d.edge([(610,410),(405,410)],'[completed]',(510,390));d.edge([(240,445),(240,470)])
d.edge([(655,432.5),(505,490),(505,580),(405,580)],'[not_found]',(510,520))
d.edge([(240,615),(240,655)]);d.edge([(405,690),(555,690)]);d.edge([(720,725),(720,755)])
d.edge([(720,465),(720,517)],'[pending]',(780,490))
d.edge([(545,555),(470,555),(470,220),(240,220),(240,250)])
d.edge([(830,410),(1035,410)],'[stale]',(930,390))
d.edge([(1200,445),(1200,515)]);d.edge([(1200,585),(1200,655)]);d.edge([(1200,725),(1200,795)])
d.edge([(1200,865),(1200,920),(405,920)]);d.edge([(240,955),(240,985)])
d.note(720,140,'GET chỉ đọc; POST recover không gọi AI.\nQuá hạn = max(180 giây mặc định,\ntimeout provider + 30 giây).',h=110)
d.note(1200,180,'Nếu kết quả model về muộn:\nfinalize kiểm tra assistant dưới cùng khóa;\ntrả bản đã lưu, không ghi đè / nhân đôi.',h=120)
pages.append(('02','Đối soát và phục hồi lượt chat gián đoạn',d,
              'Pending được lưu theo tài khoản trong sessionStorage. Tải lại trang cũng tìm lượt chưa có reply trong lịch sử máy chủ.'))

d = Diagram(['NGƯỜI DÙNG', 'FRONTEND', 'BACKEND / DATABASE'])
d.dot(240,95);d.action(240,175,'Mở màn hình chat')
d.action(720,175,'Tải danh sách phiên\nKhôi phục phiên đã chọn / gần nhất')
d.action(1200,175,'Chỉ trả phiên thuộc người dùng\nTrả lịch sử có phân trang')
d.decision(240,330,'Thao tác?',190,95)
d.action(720,330,'Tạo cuộc trò chuyện mới')
d.action(1200,330,'POST sessions\nLưu phiên; trả ID')
d.action(720,460,'Chọn phiên từ danh sách')
d.action(1200,460,'GET messages\nKiểm tra quyền sở hữu')
d.action(720,590,'Sửa tên / bật tắt câu hỏi tiếp nối')
d.action(1200,590,'PATCH session dưới khóa\nLưu title / followup_enabled')
d.action(720,720,'Yêu cầu xóa; hiện xác nhận')
d.decision(720,835,'Xác nhận?',190,90)
d.action(1200,835,'DELETE session\nXóa lịch sử; vô hiệu báo cáo phụ thuộc')
d.merge(720,945);d.action(240,945,'Cập nhật danh sách và hội thoại')
d.dot(240,1010,True)
d.edge([(240,107),(240,140)]);d.edge([(405,175),(555,175)]);d.edge([(885,175),(1035,175)])
d.edge([(1200,210),(1200,245),(240,245),(240,282)])
d.edge([(335,330),(555,330)],'[tạo]',(455,310));d.edge([(885,330),(1035,330)])
d.edge([(240,377),(240,460),(555,460)],'[chọn]',(435,442));d.edge([(885,460),(1035,460)])
d.edge([(240,460),(240,590),(555,590)],'[sửa]',(435,572));d.edge([(885,590),(1035,590)])
d.edge([(240,590),(240,720),(555,720)],'[xóa]',(435,702));d.edge([(720,755),(720,790)])
d.edge([(815,835),(1035,835)],'[có]',(925,815))
d.edge([(720,880),(720,933)],'[không]',(775,910))
d.edge([(1365,330),(1410,330),(1410,945),(732,945)])
d.edge([(1365,460),(1410,460)]);d.edge([(1365,590),(1410,590)]);d.edge([(1365,835),(1410,835)])
d.edge([(708,945),(405,945)]);d.edge([(240,980),(240,995)])
d.note(240,850,'Khi còn lượt chưa đối soát:\nkhóa tạo / chọn / xóa phiên để\nkhông trộn kết quả giữa các phiên.',w=395,h=105)
pages.append(('03','Quản lý phiên và tùy chọn hội thoại',d,
              'Lịch sử được lưu trong tài khoản. Tùy chọn hỏi tiếp được backend áp dụng khi tạo prompt và kiểm tra lại trước khi lưu kết quả.'))

d = Diagram(['NGƯỜI DÙNG', 'FRONTEND', 'BACKEND / DATABASE'])
d.dot(1200,95);d.action(1200,175,'Tin có dữ kiện định lượng rõ ràng\nTrích proposal bằng quy tắc')
d.action(1200,285,'Lưu proposal pending\nTrả metadata cho chủ hội thoại')
d.action(720,285,'Hiển thị form ngày và chỉ số\nChưa tự lưu vào check-in')
d.action(240,285,'Xem và chỉnh dữ liệu đề xuất')
d.decision(240,420,'Lưu đề xuất?',190,95)
d.action(720,420,'POST confirm=false')
d.action(1200,420,'Đánh dấu rejected\nKhông tạo check-in')
d.action(240,580,'Xác nhận ngày và các chỉ số')
d.action(720,580,'POST confirm=true + dữ liệu đã sửa')
d.action(1200,580,'Kiểm tra chủ tin, proposal pending\nValidate ngày / thang đo; khóa dữ liệu')
d.decision(1200,710,'Hợp lệ và\nkhông xung đột?',230,110)
d.action(720,710,'Hiển thị lỗi; giữ dữ liệu form\nNgười dùng sửa hoặc bỏ qua')
d.action(1200,850,'Tạo / bổ sung trường còn thiếu\nĐánh dấu confirmed; vô hiệu report cũ')
d.action(720,960,'Cập nhật trạng thái thẻ\nNếu đã lưu: tải lại check-in')
d.dot(240,960,True)
d.edge([(1200,107),(1200,140)]);d.edge([(1200,210),(1200,250)])
d.edge([(1035,285),(885,285)]);d.edge([(555,285),(405,285)]);d.edge([(240,320),(240,372)])
d.edge([(335,420),(555,420)],'[bỏ qua]',(445,400));d.edge([(885,420),(1035,420)])
d.edge([(1365,420),(1410,420),(1410,960),(885,960)])
d.edge([(240,467),(240,545)],'[lưu]',(285,505));d.edge([(405,580),(555,580)]);d.edge([(885,580),(1035,580)])
d.edge([(1200,615),(1200,655)])
d.edge([(1085,710),(885,710)],'[không]',(975,690))
d.edge([(555,710),(40,710),(40,285),(75,285)])
d.edge([(1200,765),(1200,815)],'[có]',(1240,790));d.edge([(1200,885),(1200,960),(885,960)])
d.edge([(555,960),(255,960)])
d.note(240,845,'Không ghi đè số liệu đã khai báo khác.\nMột proposal chỉ xác nhận / từ chối một lần.\nKhông gọi thêm model để trích dữ liệu.',h=115)
pages.append(('04','Xác nhận dữ liệu check-in từ hội thoại',d,
              'Cả response gửi tin, lịch sử và đối soát đều trả proposal / trạng thái. Nội dung prompt và source_refs vẫn giữ nội bộ.'))

d = Diagram(['NGƯỜI DÙNG', 'FRONTEND', 'BACKEND / DATABASE'])
d.dot(240,95);d.action(240,195,'Đọc câu trả lời AI')
d.action(240,325,'Chọn Hữu ích / Chưa hữu ích\nhoặc trạng thái gợi ý')
d.action(720,325,'PATCH feedback theo ID assistant\nChờ xác nhận trước khi cập nhật')
d.action(1200,325,'Xác thực chủ tin và role assistant\nValidate giá trị feedback')
d.decision(1200,470,'Hợp lệ?',190,95)
d.action(720,470,'Hiện lỗi; giữ trạng thái đã lưu')
d.dot(240,470,True)
d.action(1200,620,'Khóa message; gộp feedback\nGiữ stage / strategy / metadata khác')
d.action(720,620,'Áp dụng feedback từ server')
d.action(240,620,'Thấy lựa chọn đã được ghi nhận')
d.action(240,790,'Mở lại phiên / tải lại trang')
d.action(720,790,'GET lịch sử hội thoại')
d.action(1200,790,'Trả feedback đã lưu trong metadata')
d.action(720,935,'Khôi phục nút và trạng thái gợi ý')
d.dot(240,935,True)
d.edge([(240,107),(240,160)]);d.edge([(240,230),(240,290)])
d.edge([(405,325),(555,325)]);d.edge([(885,325),(1035,325)]);d.edge([(1200,360),(1200,422)])
d.edge([(1105,470),(885,470)],'[không]',(1000,450));d.edge([(555,470),(255,470)])
d.edge([(1200,517),(1200,585)],'[có]',(1238,550))
d.edge([(1035,620),(885,620)]);d.edge([(555,620),(405,620)])
d.edge([(240,655),(240,755)]);d.edge([(405,790),(555,790)]);d.edge([(885,790),(1035,790)])
d.edge([(1200,825),(1200,935),(885,935)]);d.edge([(555,935),(255,935)])
d.note(720,160,'helpful: true / false / null\nGợi ý: saved / tried / skipped / none\nFeedback không kích hoạt huấn luyện model.',h=115)
pages.append(('05','Đánh giá câu trả lời và lưu feedback',d,
              'Có thể bỏ đánh giá bằng cách bấm lại lựa chọn hiện tại. Feedback được khôi phục khi chuyển phiên hoặc tải lại ứng dụng.'))

sections = []
for number, title, diagram, caption in pages:
    svg = diagram.svg()
    (ROOT / f'activity-{number}.svg').write_text(svg, encoding='utf-8')
    sections.append(f'<section><header><div><span>MINDCARE · ACTIVITY DIAGRAM</span><h1>{number}. {title}</h1></div><div class="version">Bản triển khai · 30/11/2026<br/>Chat AI · Phạm vi đã xác nhận</div></header><div class="diagram">{svg}</div><footer><p>{escape(caption)}</p><div><b>Ký hiệu:</b> ● Bắt đầu · ◎ Kết thúc · Hộp bo góc: hoạt động · Hình thoi: điều kiện / hợp nhất · [ ]: điều kiện nhánh</div><small>Nguồn: mindcare/services/chat.py · mindcare/api/chat.py · src/hooks/useChat.ts · src/components/ChatControls.tsx — Trang {number}/05</small></footer></section>')
html = '''<!doctype html><html lang="vi"><head><meta charset="utf-8"><title>MindCare — Activity diagram tính năng Chat AI</title><style>
@page { size: A3 landscape; margin: 10mm 12mm; }
* { box-sizing: border-box; } body { margin:0; color:#173b32; font-family:"DejaVu Sans",Arial,sans-serif; background:#e8eeeb; }
section { width:396mm; height:277mm; margin:10mm auto; padding:0; background:white; break-after:page; display:flex; flex-direction:column; }
section:last-child { break-after:auto; } header { height:22mm; display:flex; justify-content:space-between; align-items:center; border-bottom:1px solid #b9cfc5; flex:none; }
header span { font-size:9pt; letter-spacing:1.5px; } h1 { font-size:19pt; margin:2mm 0; font-weight:700; } .version { font-size:9pt; line-height:1.5; text-align:right; }
.diagram { height:233mm; display:flex; justify-content:center; padding-top:3mm; } svg { width:100%; height:100%; }
footer { height:22mm; font-size:9pt; line-height:1.5; border-top:1px solid #cbd5e1; padding-top:2mm; } footer p { margin:0 0 1mm; } footer small { display:block; margin-top:1mm; font-size:8pt; color:#536a61; }
@media print { body { background:white; } section { margin:0; } * { print-color-adjust:exact; -webkit-print-color-adjust:exact; } }
</style></head><body>''' + ''.join(sections) + '''<script>
window.diagramReady = document.fonts.ready.then(() => {
  for (const text of document.querySelectorAll('text[data-max-width]')) {
    const width = text.getComputedTextLength(), available = Number(text.dataset.maxWidth);
    if (width > available) text.setAttribute('font-size', Number(text.getAttribute('font-size')) * available / width);
  }
});
</script></body></html>'''
(ROOT / 'report.html').write_text(html, encoding='utf-8')
print(f'Generated {len(pages)} vector diagrams and {ROOT / "report.html"}')
