# SolarApp — Home Assistant integration

ส่งค่าจาก Home Assistant ขึ้นระบบ SolarApp และรับคำสั่ง (เช่น Export limit) จาก SolarApp
ตั้งค่าผ่านหน้า UI ไม่ต้องแก้ YAML และไม่ต้องลง Python เพิ่ม (รันใน Home Assistant เอง)
ต้องใช้ Home Assistant 2024.10 ขึ้นไป

## ติดตั้งผ่าน HACS

1. HACS → ⋮ (มุมขวาบน) → **Custom repositories**
2. ใส่ `https://github.com/iioiisj-creator/solarapp-homeassistant` ประเภท **Integration** → Add
3. ค้นหา **SolarApp** → **Download** → รีสตาร์ท Home Assistant
4. Settings → Devices & services → **Add integration** → **SolarApp**
5. ใส่ที่อยู่ SolarApp (เช่น `https://solarapp.mangkorn.co.th`) และ **โทเค็นเกตเวย์** (`sag_…`)
   จากหน้า "เชื่อมต่อ Home Assistant / Local API" ของไซต์ใน SolarApp

ทางอื่น: คำสั่งเดียวใน Terminal & SSH จากหน้าเกตเวย์ของ SolarApp หรือคัดลอกโฟลเดอร์
`custom_components/solarapp` ไปไว้ที่ `/config/custom_components/solarapp` แล้วรีสตาร์ท

## ทำอะไร

- **ส่งข้อมูล** ทุก 60 วินาที (ปรับได้ 30–300): ค่าของ entity ที่ **จับคู่ไว้ใน SolarApp**
  (integration ถามรายการจาก SolarApp เอง) พร้อมหน่วย (`unit_of_measurement`) และ `device_class`
  ให้ SolarApp ตรวจ/แนะนำการแปลงหน่วย · ค่า `unavailable` / `unknown` และค่าที่ไม่อัปเดตนานเกินกำหนด **ไม่ส่ง** (ไม่เติม 0)
- **ไม่ทิ้งข้อมูลตอนเน็ตหลุด**: ค่าที่ส่งไม่ได้เก็บไว้ในเครื่อง (สูงสุด 50,000 ค่า ข้าม restart ได้)
  แล้วส่งย้อนหลังตามเวลาจริงเมื่อเชื่อมต่อได้อีกครั้ง
- **รับคำสั่ง** (ปิดได้): สั่งได้เฉพาะ number / select / switch / time และ input_* ของ entity ที่ตรงชนิด
  จำกัดรายการ entity ที่ให้สั่งได้ใน Configure · รอ entity แสดงค่าใหม่ (20 วินาที) แล้วรายงานผล ·
  service ที่ค้างเกิน 30 วินาทีรายงานว่า "ไม่ทราบผล" ไม่ทำให้ระบบรับคำสั่งค้าง · รายงานผลที่ส่งไม่ถึงจะส่งซ้ำได้ 30 นาที
- **ถ้าโทเค็นถูกยกเลิก** Home Assistant จะขึ้นให้ใส่โทเค็นใหม่ (Re-authenticate) · เปลี่ยนที่อยู่/โทเค็นได้ที่ **Reconfigure** โดยไม่ต้องลบ
- **ตรวจสถานะ**: sensor สถานะ / ส่งล่าสุด / ค่าที่ระบบรับ / ค่าที่รอส่ง, ปุ่ม **ส่งข้อมูลทันที**, Download diagnostics (ซ่อนโทเค็น)
  — สถานะบอกเมื่อ SolarApp ไม่รับค่า (เช่นนาฬิกาเครื่อง HA เดินผิด) ไม่ใช่ขึ้นว่าส่งได้ปกติ

## ตัวเลือก (Configure)

**หน้า 1 — entity ที่จะส่งเพิ่ม** (นอกจากที่จับคู่ใน SolarApp): รายการติ๊กเลือกของ sensor กำลังไฟ / พลังงาน /
แบตเตอรี่ / แรงดัน / กระแส / แสง (ตัวที่จับคู่ใน SolarApp แล้วไม่แสดง) · ทางลัด **⭐ ติ๊กตัวที่แนะนำให้** แล้วกด Submit
ระบบติ๊กให้และแสดงหน้าเดิมให้ตรวจ — แนะนำ = sensor บนอุปกรณ์เดียวกับ entity ที่จับคู่แล้ว (เช่นอินเวอร์เตอร์ตัวเดียวกัน),
sensor แสง (lux / irradiance) และชื่อที่มีคำอย่าง pv, solar, battery, grid, load, export, import, meter ที่มีค่าเป็นตัวเลขอยู่ ·
มีทางลัดติ๊กทั้งหมด / เอาออกทั้งหมด และช่อง entity อื่นสำหรับตัวที่ไม่อยู่ในรายการ ·
เลือก "ใช้ตามที่ติ๊กไว้" แล้วกด Submit เพื่อไปหน้า 2

**หน้า 2 — การส่งและการรับคำสั่ง**

| ตัวเลือก | ค่าเริ่มต้น |
|---|---|
| ส่งทุก (วินาที) | 60 (30–300) |
| ไม่ส่งค่าที่ไม่อัปเดตนานเกิน (นาที, 0 = ส่งเสมอ) | 30 |
| รับคำสั่งจาก SolarApp | เปิด |
| ถามคำสั่งทุก (วินาที) | 30 |
| entity ที่ให้ SolarApp สั่งได้ | ว่าง = number/select/switch/time ใดก็ได้ |

ถ้าเคยตั้งแบบ YAML (`rest_command` / `packages/solarapp*.yaml`) ให้ลบออก จะได้ไม่ส่งซ้ำ

## ทดสอบ (สำหรับนักพัฒนา)

```bash
python3 -m unittest discover -s tests                        # logic, ไม่ต้องมี Home Assistant
pip install pytest-homeassistant-custom-component && pytest   # ใน Home Assistant จริง (tests_ha)
```
