"""BOC deterministic typography renderer. Internal HTTP service; no external fetches."""
import base64, binascii, hmac, io, json, os, re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont, ImageOps

W,H=1080,1350
MARGIN=80
HEAD_Y=252
HEAD_SIZE, HEAD_STEP=64,74
BODY_SIZE, BODY_STEP=34,48
CTA_SIZE, CTA_STEP=32,42
GAP=24
FONT_DIR=Path(os.environ.get('FONT_DIR','/fonts'))
FONT_FILES={'head':('Poppins-Bold.ttf',HEAD_SIZE,'bold'), 'body':('Poppins-Regular.ttf',BODY_SIZE,'regular'), 'cta':('Poppins-SemiBold.ttf',CTA_SIZE,'semibold')}
Image.MAX_IMAGE_PIXELS=24_000_000

class RenderError(ValueError): pass

def fonts():
    result={}
    for k,(filename,size,style) in FONT_FILES.items():
        path=FONT_DIR/filename
        if not path.is_file(): raise RenderError(f'Missing required font: {filename}; no fallback permitted')
        f=ImageFont.truetype(str(path),size)
        name,weight=f.getname()
        family=name.lower().replace(' ','').replace('-',''); face=weight.lower().replace(' ','').replace('-','')
        # Static fonts can report the legacy family name (Poppins SemiBold / Regular).
        if (family,face) not in {('poppins',style),('poppins'+style,'regular')}:
            raise RenderError(f'Invalid font identity: {filename} ({name}, {weight})')
        result[k]=f
    return result

def decode(encoded,label):
    if not isinstance(encoded,str) or len(encoded)>28*1024*1024: raise RenderError(f'Invalid/oversize {label}')
    try:
        raw=base64.b64decode(encoded,validate=True)
        with Image.open(io.BytesIO(raw)) as im:
            if im.format!='PNG' or getattr(im,'n_frames',1)!=1 or im.width*im.height>24_000_000: raise RenderError(f'{label}: expected single PNG')
            im.load(); return im.convert('RGBA')
    except (OSError,binascii.Error,Image.DecompressionBombError) as e: raise RenderError(f'Cannot decode {label}') from e

def clean(value,label,max_len,required=True):
    if not isinstance(value,str) or len(value)>max_len or (required and not value.strip()): raise RenderError(f'Invalid approved {label}')
    if any(ord(c)<32 and c not in '\n\r\t' for c in value): raise RenderError(f'Control character in {label}')
    return ' '.join(value.split())

def wrap(text,font,max_width):
    lines=[]; line=''
    for word in text.split():
        candidate=(line+' '+word).strip()
        if font.getlength(candidate)<=max_width and font.getbbox(candidate,anchor='ls')[2]<=max_width:
            line=candidate
        else:
            if not line: raise RenderError('Single word exceeds fixed text width')
            lines.append(line);line=word
            if font.getlength(line)>max_width or font.getbbox(line,anchor='ls')[2]>max_width: raise RenderError('Single word exceeds fixed text width')
    if line:lines.append(line)
    if ' '.join(lines)!=text: raise RenderError('Text wrapping changed approved text')
    return lines

def line_mask(line,font):
    # Render at a common baseline, then measure the actual ink, not the em box.
    left,top,right,bottom=font.getbbox(line,anchor='ls')
    mask=Image.new('L',(right-left+4,bottom-top+4))
    ImageDraw.Draw(mask).text((2-left,2-top),line,font=font,anchor='ls',fill=255)
    bb=mask.getbbox()
    if not bb: raise RenderError('Empty text glyph')
    return mask.crop(bb),(bb[0]+left-2,bb[1]+top-2)

def text_block(lines,font,step,top,x,width,align='left'):
    masks=[line_mask(l,font) for l in lines]
    baseline=top-masks[0][1][1]; layer=Image.new('L',(W,H)); boxes=[]; baselines=[]
    for i,(mask,(ox,oy)) in enumerate(masks):
        yy=baseline+i*step+oy
        xx=x if align=='left' else x+(width-mask.width)//2
        box=(xx,yy,xx+mask.width,yy+mask.height)
        if box[0]<x or box[2]>x+width or box[1]<0 or box[3]>H: raise RenderError('Text exceeds fixed safe area')
        if boxes and yy<boxes[-1][3]: raise RenderError('Glyphs overlap at locked line height')
        layer.paste(mask,(xx,yy));boxes.append(box);baselines.append(baseline+i*step)
    return layer,{'lines':lines,'line_count':len(lines),'line_height':step,'baselines':baselines,'ink_top':min(b[1] for b in boxes),'ink_bottom':max(b[3] for b in boxes),'boxes':boxes}

def luminance(rgb):
    vals=[c/255 for c in rgb]; vals=[v/12.92 if v<=.04045 else ((v+.055)/1.055)**2.4 for v in vals]
    return .2126*vals[0]+.7152*vals[1]+.0722*vals[2]

def contrast(bg,mask,color):
    # Check actual strong glyph pixels against the existing brand background.
    bbox=mask.getbbox(); m=mask.crop(bbox); b=bg.crop(bbox).convert('RGB'); lc=luminance(color); worst=21.0
    cache={}
    for p,a in zip(b.get_flattened_data(),m.get_flattened_data()):
        if a<192:continue
        if p not in cache:
            lb=luminance(p); cache[p]=(max(lc,lb)+.05)/(min(lc,lb)+.05)
        worst=min(worst,cache[p])
    return round(worst,3)

def paint(bg,mask,color):
    solid=Image.new('RGBA',(W,H),(*color,255));solid.putalpha(mask);bg.alpha_composite(solid)

def prepare(payload,fs=None):
    fs=fonts() if fs is None else fs
    brand=payload['brand_layers']; approved=payload['approved_text']; kind=payload['background_color']
    bg=decode(brand['background'],'background'); logo=decode(brand['logo'],'logo')
    if bg.size!=(W,H) or bg.getchannel('A').getextrema()!=(255,255): raise RenderError('Background must be opaque 1080x1350')
    if not (1<=logo.width<=145 and 1<=logo.height<=128 and logo.getchannel('A').getbbox()): raise RenderError('Invalid original logo')
    if kind not in ('WHITE','BLUE'): raise RenderError('Unsupported brand color')
    if (int(brand['logo_x']),int(brand['logo_y']))!=((W-logo.width)//2,80) and (int(brand['logo_x']),int(brand['logo_y']))!=((W-logo.width+1)//2,80): raise RenderError('Logo position mismatch')
    # Existing normalized logo height can differ between blue and white assets. Lock optical gap to 45 px; never above protected header.
    logo_bottom=80+logo.height; head_top=max(HEAD_Y,logo_bottom+45)
    head=clean(approved['headline'],'headline',65); body=clean(approved['body'],'body',170); cta=clean(approved.get('cta',''),'CTA',100,False)
    # Align actual visible ink at the same left margin, independent of glyph side bearings.
    tx=MARGIN; tw=W-2*MARGIN
    hl=wrap(head,fs['head'],tw); bl=wrap(body,fs['body'],tw)
    if len(hl)>3 or len(bl)>5: raise RenderError('Approved copy exceeds locked line count; no font shrink or silent rewriting')
    hm,hq=text_block(hl,fs['head'],HEAD_STEP,head_top,tx,tw)
    bm,bq=text_block(bl,fs['body'],BODY_STEP,hq['ink_bottom']+GAP,tx,tw)
    if hq['ink_top']!=head_top or bq['ink_top']-hq['ink_bottom']!=GAP: raise RenderError('Locked spacing check failed')
    art_bottom=1250; cm=None; cq=None
    if cta:
        cl=wrap(cta,fs['cta'],tw)
        if len(cl)>2: raise RenderError('CTA exceeds 2 locked lines')
        cm,cq=text_block(cl,fs['cta'],CTA_STEP,1160,tx,tw,'center')
        height=cq['ink_bottom']-cq['ink_top']; ctop=1210-height//2
        cm,cq=text_block(cl,fs['cta'],CTA_STEP,ctop,tx,tw,'center')
        art_bottom=cq['ink_top']-32
    art_top=bq['ink_bottom']+32
    if art_bottom-art_top<200: raise RenderError('Not enough illustration area at fixed typography size')
    # Fixed typography, varying artwork scale/alignment; no art may enter text/CTA regions.
    style=payload.get('layout','FREEFORM_CUTOUT')
    if style in ('SPLIT_EDITORIAL','FREEFORM_CUTOUT'):
        aw=780; ax=80 if int(payload['slide_number'])%2==0 else W-80-aw
    else: aw=W-160; ax=80
    color=(255,255,255) if kind=='BLUE' else (6,70,74)
    checks={'headline':contrast(bg,hm,color),'body':contrast(bg,bm,color)}
    if cm is not None:checks['cta']=contrast(bg,cm,color)
    if min(checks.values())<4.5: raise RenderError('Brand background contrast below 4.5:1 at approved text position')
    report={'policy':'BOC_TYPOGRAPHY_LOCK_V4','font_family':'Poppins','headline_font_size':HEAD_SIZE,'body_font_size':BODY_SIZE,'cta_font_size':CTA_SIZE,'headline':hq,'body':bq,'cta':cq,'headline_to_body_gap':GAP,'logo_bottom_y':logo_bottom,'logo_to_headline_gap':hq['ink_top']-logo_bottom,'illustration_box':[ax,art_top,aw,art_bottom-art_top],'contrast_min':checks,'approved_text':{'headline':approved['headline'],'body':approved['body'],'cta':approved.get('cta','')},'status':'PASS'}
    return bg,logo,(hm,bm,cm),color,report

def render(payload,fs=None):
    bg,logo,masks,color,report=prepare(payload,fs)
    art=decode(payload['artwork_base64'],'artwork')
    a=art.getchannel('A'); hist=a.histogram(); pixels=art.width*art.height
    if sum(hist[:6])/pixels<.15 or sum(hist[33:])/pixels<.005: raise RenderError('Artwork needs genuine transparency and meaningful visible content')
    # Ignore only near-invisible alpha noise; never crop meaningful artwork.
    a=a.point(lambda x:0 if x<8 else x);art.putalpha(a); bbox=a.getbbox()
    if not bbox:raise RenderError('Empty artwork')
    art=art.crop(bbox); x,y,w,h=report['illustration_box']; art=ImageOps.contain(art,(w,h),Image.Resampling.LANCZOS)
    pos=(x+(w-art.width)//2,y+(h-art.height)//2)
    bg.alpha_composite(art,pos);bg.alpha_composite(logo,(int(payload['brand_layers']['logo_x']),80))
    for mask in masks:
        if mask is not None:paint(bg,mask,color)
    report['artwork_placement']=[*pos,art.width,art.height]
    out=io.BytesIO();bg.save(out,format='PNG',compress_level=6)
    return {'status':'PASS','png_base64':base64.b64encode(out.getvalue()).decode(),'typography_qc':report,'width':W,'height':H}

class Handler(BaseHTTPRequestHandler):
    def respond(self,status,data):
        body=json.dumps(data,ensure_ascii=False).encode(); self.send_response(status); self.send_header('Content-Type','application/json'); self.send_header('Content-Length',str(len(body))); self.end_headers(); self.wfile.write(body)
    def authorized(self):
        token=os.environ.get('RENDER_TOKEN',''); supplied=self.headers.get('X-BOC-Renderer-Token','');return len(token)>=32 and not token.startswith('REPLACE_') and hmac.compare_digest(token.encode(),supplied.encode())
    def do_GET(self):
        if self.path=='/healthz':return self.respond(200,{'status':'READY'})
        if self.path!='/health':return self.respond(404,{'status':'NOT_FOUND'})
        if not self.authorized():return self.respond(401,{'status':'UNAUTHORIZED'})
        try:fonts();self.respond(200,{'status':'READY','font_family':'Poppins','policy':'BOC_TYPOGRAPHY_LOCK_V4'})
        except Exception as e:self.respond(422,{'status':'FAIL','error':str(e)})
    def do_POST(self):
        if not self.authorized():return self.respond(401,{'status':'UNAUTHORIZED'})
        if self.path not in ('/preflight','/render'):return self.respond(404,{'status':'NOT_FOUND'})
        try:
            n=int(self.headers.get('Content-Length','0'))
            if not 0<n<=64*1024*1024:raise RenderError('Invalid payload length')
            p=json.loads(self.rfile.read(n));fs=fonts()
            if self.path=='/preflight':
                *_,report=prepare(p,fs); result={'status':'PASS','typography_qc':report}
            else:result=render(p,fs)
            self.respond(200,result)
        except (RenderError,KeyError,ValueError,TypeError,OSError) as e:self.respond(422,{'status':'FAIL','error':str(e)})
        except Exception:self.respond(500,{'status':'FAIL','error':'Unexpected renderer failure'})
    def log_message(self,fmt,*args):
        # HTTP path/status only; no payload or credentials.
        super().log_message(fmt,*args)

if __name__=='__main__':
    if len(os.environ.get('RENDER_TOKEN',''))<32 or os.environ.get('RENDER_TOKEN','').startswith('REPLACE_'):raise SystemExit('RENDER_TOKEN must have at least 32 characters')
    fonts()  # fail startup rather than use substitutes
    from http.server import HTTPServer
    HTTPServer(('0.0.0.0',int(os.environ.get('PORT','8080'))),Handler).serve_forever()
