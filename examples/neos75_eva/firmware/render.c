// SPDX-License-Identifier: GPL-3.0-only
/* All pixels are RGB565. No host fonts, WebView, heap or floating point.
   Coordinates follow the existing 480 x 360 eva_limit.html artwork. */
#include "render.h"
#include "glyphs.h"
#include "segments.h"

typedef uint32_t Ink;
typedef uint16_t Pixel;
typedef struct {
    Pixel *data;
    int top, bottom;
} Surface;
static inline Pixel *rowAt(Surface *f,int y) {
    return f->data+(y-f->top)*LCD_W;
}
static inline int firstRow(Surface *f,int start) {return start>f->top?start:f->top;}
static inline int endRow(Surface *f,int end) {return end<f->bottom?end:f->bottom;}
typedef struct {
    Ink panel, edge, text, led, small, tick, idle, on, rail, power, line, bar, trim, matte;
    Ink rim[2];
} Palette;
static const Palette palettes[] = {
  {0x050300,0xffb032,0xffb432,0xffb01c,0xffb01c,0x50e4ff,0x483013,0xffe158,
   0x020407,0x0b0500,0xf5a627,0xff290f,0x070907,0,
   {0xffd207,0x83d038}},
  {0x17123f,0xaba4f3,0xf5f7ff,0xff2341,0xff2341,0xe6eeff,0x847eb0,0xff1632,
   0x3a326e,0xb8ceff,0xaeabff,0xff3332,0xe4eaff,0x030313,
   {0xff74c6,0x8a95ff}},
  {0x130e05,0xffea94,0xfff0ad,0xffe93d,0xffb735,0xffffb0,0x775230,0xfff9bf,
   0x452b03,0x764211,0xfff297,0xfff6be,0xfff399,0,
   {0xff7821,0xfff297}},
  {0x2b082f,0xef8dde,0xf5f7ff,0xff58bc,0xfe8edd,0xffcdf6,0xc768a1,0x9c0052,
   0x661746,0xffc1d9,0xaeabff,0xff3332,0xe4eaff,0x030313,
   {0xffc1d9,0xe583ff}},
  {0x190000,0xff4932,0xff5c3d,0xff361f,0xff4e2c,0xffab8c,0x711b10,0xffd3b0,
   0x270303,0xa70c00,0xff2912,0xff3c18,0xff9675,0,
   {0x990304,0xff5123}}
};

static inline Pixel rgb(Ink x) {
    return (Pixel)(((x>>8)&0xf800u) | ((x>>5)&0x7e0u) | ((x>>3)&0x1fu));
}
static inline Ink expand(Pixel x) {
    return ((x&0xf800u)<<8) | ((x&0x7e0u)<<5) | ((x&0x1fu)<<3);
}
/* a in [0,256] */
static inline Ink mix(Ink x, Ink y, unsigned a) {
    const Ink rb=0xff00ff, g=0xff00;
    return ((((x&rb)*(256-a)+(y&rb)*a)>>8)&rb) |
           ((((x&g)*(256-a)+(y&g)*a)>>8)&g);
}
static inline int clip(int v, int top) { return v<0?0:v>top?top:v; }

static void rect(Surface *f,int x,int y,int w,int h,Ink color) {
    Pixel p=rgb(color);
    for(int j=firstRow(f,y);j<endRow(f,y+h);j++) {
        Pixel *row=rowAt(f,j)+x;
        for (int i=0;i<w;i++) row[i]=p;
    }
}
static void frame(Surface *f,int x,int y,int w,int h,Ink fg,Ink bg) {
    rect(f,x,y,w,h,fg);
    rect(f,x+1,y+1,w-2,h-2,bg);
}
/* Seek across compressed runs, including those crossing a scanline. */
static const uint8_t *seekRun(const uint8_t *p, int skip, int *left, int *level) {
    while(skip>0) {
        int r=*p++;
        skip-=(r&15)+1;
        *level=r>>4;
    }
    *left=-skip;
    return p;
}
static void label(Surface *f, int idx, int cx,int cy,Ink color) {
    const Glyph *g=&glyphs[idx];
    int top=cy-g->h/2, start=firstRow(f,top), end=endRow(f,top+g->h);
    if(start>=end) return;
    int left=0,alpha=0;
    const uint8_t *p=seekRun(glyph_data+g->off,(start-top)*g->w,&left,&alpha);
    alpha*=17;
    for (int y=start;y<end;y++) {
        Pixel *dst=rowAt(f,y)+cx-g->w/2;
        for(int x=0;x<g->w;x++) {
            if(!left) {
                unsigned r=*p++;
                alpha=(r>>4)*17;
                left=(int)(r&15)+1;
            }
            if(alpha) dst[x]=alpha==255 ? rgb(color) : rgb(mix(expand(dst[x]),color,alpha));
            left--;
        }
    }
}
/* A digit's compressed runs cross strip boundaries. Resume the cursor from
   the preceding strip instead of rescanning from the first pixel. */
typedef struct {const uint8_t *next; int count,level;} Run;
static void digit(Surface *f,int x,int y,int pos,Run *run,const Pixel *colors) {
    int w=pos>3?39:57, h=pos>3?111:151;
    int start=firstRow(f,y), end=endRow(f,y+h);
    if(start>=end) return;
    const uint8_t *q=run->next;
    int count=run->count,k=run->level;
    for(int j=start;j<end;j++) {
        Pixel *dst=rowAt(f,j)+x;
        int l=w;
        while(l) {
            if(!count) { int a=*q++; k=a>>4; count=1+(a&15); }
            int m=count<l?count:l;
            l-=m; count-=m;
            Pixel v=colors[k];
            while(m--) *dst++=v;
        }
    }
    run->next=q; run->count=count; run->level=k;
}

#include "metal.h"
uint32_t eva_asset_bytes(void) {
    return sizeof glyphs + sizeof glyph_data + sizeof segment_pos + sizeof segment_data + sizeof palettes + EVA_METAL_BYTES;
}

static void surround(Surface *f,int theme,const Palette *p) {
    paintMetal(f,theme,p);
    for(int k=0;k<12;k++) {
        int x=29+k*39;
        rect(f,x,6,2,6,p->tick); rect(f,x+6,6,2,6,p->tick);
        rect(f,x+3,15,2,7,p->trim);
    }
    for(int k=0;k<16;k++) {
        rect(f,1,21*k+27,4,2,p->tick);
        if(k<15) rect(f,17,k*21+27,5,2,p->trim);
    }
    for(int k=0;k<11;k++) {
        rect(f,132+k*33,295,2,5,p->tick);
        rect(f,132+k*33,307,2,5,p->tick);
    }
    /* Keep the metal continuous to the left of the title frame. */
    rect(f,22,49,2,4,p->trim); rect(f,22,66,2,5,p->trim);
    rect(f,37,37,2,5,p->trim); rect(f,43,37,2,5,p->trim);
    rect(f,187,37,2,5,p->trim);
    for(int j=0;j<4;j++) rect(f,211+j*82,52,2,6,p->trim);

    for(int y=firstRow(f,46);y<endRow(f,360);y++) {
        int l=y<265?39:39-(y-265)*59/95;
        int r=y<62?190+(y-46)*11/16:y<=242?466:100-(y-242)*82/118;
        if(l>0) rect(f,l,y,1,1,p->edge);
        rect(f,clip(l+1,479),y,r-clip(l+1,479),1,p->panel);
        rowAt(f,y)[r]=rgb(p->edge);
    }
    rect(f,39,46,151,1,p->edge); rect(f,201,62,266,1,p->edge);
    rect(f,100,242,367,1,p->edge);
    for(int x=0;x<42;x++) rect(f,x,316+x*10/42,1,2,p->edge);
    for(int t=0;t<2;t++) for(int k=0;k<5;k++){
        rect(f,5-k/2+t*38,310+k+t*9,2,1,p->tick);
        rect(f,2-k/2+t*37,319+k+t*8,2,1,p->tick);
    }
}
static void lamp(Surface *f,const Palette *p, int y, int internal, int lit) {
    Ink color=lit?p->on:p->idle;
    frame(f,377,y,83,54,lit?p->edge:color,lit?p->power:p->matte);
    if(lit) for(int j=firstRow(f,y+1);j<endRow(f,y+53);j++) for(int x=0;x<17;x++)
        if(((j-y+x)&15)<8) rowAt(f,j)[441+x]=rgb(0xff0918);
    label(f,internal?G_INTERNAL_JP:G_EXTERNAL_JP,409,y+21,color);
    label(f,internal?G_INTERNAL_EN:G_EXTERNAL_EN,409,y+43,color);
}
static void title(Surface *f,const Palette *p,int timer) {
    label(f,timer?G_TIMER_JP:G_CLOCK_JP,119,69,p->text);
    label(f,timer?G_TIMER_EN:G_CLOCK_EN,302,75,p->text);
}
static void colon(Surface *f,const Palette *p,int timer) {
    if(timer) rect(f,283,224,7,8,p->small);
    else {
        rect(f,283,161,6,6,p->small);
        rect(f,283,208,6,6,p->small);
    }
}
static void badge(Surface *f,const Palette *p,int marker) {
    frame(f,295,95,74,29,p->edge,p->panel);
    for(int k=0;k<4;k++) {
        rect(f,298+k,98,1,7-2*k,p->edge);
        rect(f,365-k,114+2*k,1,7-2*k,p->edge);
    }
    label(f,marker,332,109,p->text);
}
static int internalPower(int timer,int state) {return timer&&state!=EVA_READY;}
static int gearOf(int timer,int state) {
    return !timer?2:state==EVA_PAUSED?1:state==EVA_RUNNING?3:0;
}
static void gearLight(Surface *f,const Palette *p,int k,int lit) {
    rect(f,108+67*k,269,56,15,lit?p->bar:mix(p->rail,0,88));
}
static void danger(Surface *f,int theme) {
    int alert=theme==4;
    frame(f,377,250,85,37,alert?0xff9476:0xff261c,alert?0xff261c:0x240605);
    label(f,G_DANGER,419,261,alert?0xfff9da:0xff291f);
    label(f,G_EMERGENCY,419,277,alert?0xfff9da:0xff291f);
}

static void panel(Surface *f,const Palette *p,int theme,int timer,int state,int marker) {
    surround(f,theme,p);
    if(f->top<83&&f->bottom>55) title(f,p,timer);
    rect(f,431,68,2,9,p->tick); rect(f,456,68,2,9,p->tick);
    rect(f,160,131,7,8,p->led); rect(f,160,191,7,8,p->led);
    colon(f,p,timer);
    badge(f,p,marker);
    int internal=internalPower(timer,state);
    lamp(f,p,90,1,internal);
    lamp(f,p,182,0,!internal);
    frame(f,377,149,83,28,p->edge,p->rail);
    label(f,G_POWER,418,162,p->text);
    for(int x=377;x<=459;x+=82) {
        rect(f,x,84,2,4,p->tick);rect(f,x,144,2,4,p->tick);
        rect(f,x,177,2,4,p->tick);rect(f,x,237,2,5,p->tick);
    }
    int gear=gearOf(timer,state);
    for(int k=0;k<4;k++) {
        int x=106+67*k;
        frame(f,x,250,60,37,p->line,p->rail);
        for(int a=0;a<60;a+=59) {
            rect(f,x+a,244,1,4,p->trim);rect(f,x+a,288,1,4,p->trim);
        }
        label(f,G_STOP+k,x+30,261,p->text);
        gearLight(f,p,k,k==gear);
    }
    danger(f,theme);
}
static int num(Surface *f,int x,int digits,int value,Ink ink) {
    int right=x+15*digits;
    for(int j=0;j<digits;j++) {
        label(f,G_NUM0+value%10,right-8-15*j,333,ink);
        value/=10;
    }
    return right;
}
static void footer(Surface *f,const Palette *p,const Calendar *c) {
    rect(f,117,319,355,29,p->matte);
    int x=num(f,123,4,c->year,p->text);
    label(f,G_DOT,x+3,333,p->text);
    x=num(f,x+6,2,c->month,p->text);
    label(f,G_DOT,x+3,333,p->text);
    num(f,x+6,2,c->day,p->text);
    rect(f,268,322,54,22,p->text);
    label(f,G_SUN+c->weekday%7,295,333,p->matte);
    rect(f,340,322,2,22,p->tick);
    frame(f,359,325,31,17,p->text,p->matte);
    rect(f,391,329,3,8,p->text);
    if(c->battery<=100) {
        for(int i=0;i<(c->battery+10)/20;i++) rect(f,362+5*i,328,4,11,p->text);
        int n=c->battery==100 ? 3:c->battery>=10 ? 2:1;
        num(f,446-15*n,n,c->battery,p->text);
    } else {
        label(f,G_DASH,428,333,p->text);label(f,G_DASH,440,333,p->text);
    }
    if(c->charging) for(int i=0;i<20;i++) {
        int a= i<11?376-i*8/10:373-(i-11)/4;
        int b= i<9?381-i*3/9:382-(i-9);
        rect(f,a-1,322+i,b-a+2,1,p->matte);
        rect(f,a,322+i,b-a,1,p->tick);
    }
    label(f,G_PCT,456,333,p->text);
}
static void dirty(RenderCache *cache,int x,int y,int w,int h) {
    Region *d=&cache->dirty[cache->count++];
    d->x=x; d->y=y; d->w=w; d->h=h;
    cache->pixels+=(uint32_t)(w*h);
}

/* Only the instrument band is time-critical. The three remaining bands
   are independent of the changing digits. A new palette can interrupt a
   transition and simply restart at the instrument band. */
enum { NONE, INSTRUMENTS, STATUS, TITLE, BASE, FULL };
static const uint16_t startX[]={44,101,169,226,293,332};
static void render(Pixel *scratch,unsigned rows, RenderCache *cache,const Eva *e,
                   const Calendar *c,EvaBlit blit,void *ctx,int progressive) {
    cache->count=0;
    cache->pixels=0;
    if(!rows || rows>LCD_H || !scratch) return;
    int timer=e->timer;
    int state=timer?e->state:EVA_READY;
    int theme=(timer&&state!=EVA_READY&&e->warning&&e->remaining_ms<=7000)?4:e->theme%4;
    const Palette *p=palettes+theme;
    int marker=timer?(state==EVA_ENDED?G_END:G_LEFT):e->hours12?(c->hour<12?G_AM:G_PM):G_24H;
    uint32_t style=(unsigned)(theme | (timer<<4) | (state<<5) | (marker<<8));
    uint32_t key=(((((((uint32_t)c->year*13+c->month)*32+c->day)*7+c->weekday)*256+c->battery)*2)+c->charging);
    uint32_t cs=(e->remaining_ms+9)/10;
    unsigned h=e->hours12?(c->hour+11)%12+1:c->hour;
    unsigned v=timer?((cs/6000)*10000+((cs/100)%60)*100+cs%100):(h*10000+c->minute*100+c->second);
    unsigned maxsec=e->demo?9:e->duration_ms/1000;
    unsigned length=timer?(((e->remaining_ms+999)/1000)*334+maxsec/2)/(maxsec?maxsec:1)
                         :((c->second+1u)*334+30)/60;
    if(length>334) length=334;
    uint32_t prev=cache->lastStyle;
    int phase=cache->pending;
    if(!cache->initialized) phase=FULL;
    else if((prev&15u)!=(unsigned)theme) phase=INSTRUMENTS;
    if(phase&&!progressive) phase=FULL;
    cache->pending=(phase>=INSTRUMENTS && phase<BASE)?phase+1:NONE;
    cache->initialized=1;
    cache->lastStyle=style;
    int full=phase==FULL;
    int center=full||phase==INSTRUMENTS;
    int base=full||phase==BASE;
    int oldTimer=(prev>>4)&1, oldState=(prev>>5)&3;
    int mode=(oldTimer!=timer);
    int heading=mode&&!full&&phase!=TITLE;
    int separator=mode&&!center;
    int mark=(marker!=(int)(prev>>8))&&!center;
    int lamps=(internalPower(timer,state)!=internalPower(oldTimer,oldState))&&!center;
    int from=gearOf(oldTimer,oldState), to=gearOf(timer,state);
    int gears=from!=to&&!full&&phase!=STATUS;
    int date=base||key!=cache->lastFooter;
    int bar=base||length!=cache->lastBar;
    cache->lastFooter=key;
    cache->lastBar=(uint16_t)length;

    static const uint16_t bands[][2]={{0,0},{88,242},{242,292},{0,88},{292,360},{0,360}};
    int lo=bands[phase][0],hi=bands[phase][1];
    if(phase) dirty(cache,0,lo,LCD_W,hi-lo);
    if(phase==INSTRUMENTS) dirty(cache,377,250,85,37);
    if(heading) {dirty(cache,45,55,148,28);dirty(cache,201,69,203,13);}
    if(separator) dirty(cache,283,161,7,71);
    if(mark) dirty(cache,295,95,74,29);
    if(lamps) {dirty(cache,377,90,83,54);dirty(cache,377,182,83,54);}
    if(gears) {dirty(cache,108+67*from,269,56,15);dirty(cache,108+67*to,269,56,15);}
    if(!base&&bar) dirty(cache,132,302,334,3);
    if(!base&&date) dirty(cache,117,319,355,29);

    /* Pairs share edges and are safe to join without including gaps. */
    unsigned redraw=0;
    for(int i=5;i>=0;i--) {
        int n=v%10;
        v/=10;
        if(!center&&cache->digits[i]==n) continue;
        cache->digits[i]=(uint8_t)n;
        redraw|=1u<<i;
    }
    if(!center) for(int i=0;i<6;i+=2) {
        int mask=(redraw>>i)&3;
        if(mask) dirty(cache,startX[i+(mask==2)],i<4?88:128,
                       (i<4?57:39)*(1+(mask==3)),i<4?151:111);
    }
    if(!cache->count) return;
    Run run[6];
    Pixel colors[2][16];
    for(int i=0;i<6;i++) if(redraw&(1u<<i)) {
        run[i].next=segment_data+segment_pos[(i>=4)*10+cache->digits[i]];
        run[i].count=run[i].level=0;
    }
    for(int s=0;s<2;s++) if(redraw&(s?48:15)) {
        Ink bright=s?p->small:p->led;
        for(unsigned i=0;i<16;i++) colors[s][i]=rgb(mix(p->panel,bright,(i*256+7)/15));
    }

    for(int top=0;top<LCD_H;top+=(int)rows) {
        Surface s={scratch,top,clip(top+(int)rows,LCD_H)};
        if(phase&&top<hi&&s.bottom>lo) {
            int y=firstRow(&s,lo);
            Surface band={rowAt(&s,y),y,endRow(&s,hi)};
            panel(&band,p,theme,timer,state,marker);
        }
        if(phase==INSTRUMENTS&&top<287&&s.bottom>250) danger(&s,theme);
        if(heading&&top<83&&s.bottom>55) {
            rect(&s,45,55,148,28,p->panel);
            rect(&s,201,69,203,13,p->panel);
            title(&s,p,timer);
        }
        if(separator&&top<232&&s.bottom>161) {
            rect(&s,283,161,7,71,p->panel);
            colon(&s,p,timer);
        }
        if(mark&&top<124&&s.bottom>95) badge(&s,p,marker);
        if(lamps&&top<236&&s.bottom>90) {
            lamp(&s,p,90,1,internalPower(timer,state));
            lamp(&s,p,182,0,!internalPower(timer,state));
        }
        if(gears&&top<284&&s.bottom>269) {
            gearLight(&s,p,from,0); gearLight(&s,p,to,1);
        }
        if(top<239 && s.bottom>88) {
            for(int i=0;i<6;i++) if(redraw&(1u<<i))
                digit(&s,startX[i],i<4?88:128,i,&run[i],colors[i>=4]);
        }
        if(bar && top<305 && s.bottom>302) for(int x=0;x<334;x++) {
            Ink ink=(unsigned)x<length?mix(p->rim[0],p->rim[1],(unsigned)x*256/334):0x332d27;
            rect(&s,132+x,302,1,3,ink);
        }
        if(date && top<348 && s.bottom>319) footer(&s,p,c);
        if(blit) for(int k=0;k<cache->count;k++) {
            Region d=cache->dirty[k];
            int y=firstRow(&s,d.y),end=endRow(&s,d.y+d.h);
            if(y>=end) continue;
            d.y=y; d.h=end-y;
            blit(ctx,d,rowAt(&s,y)+d.x,LCD_W);
        }
    }
}
void eva_step(Pixel *scratch,unsigned rows,RenderCache *cache,const Eva *e,
              const Calendar *c,EvaBlit blit,void *ctx) {
    render(scratch,rows,cache,e,c,blit,ctx,1);
}
void eva_strips(Pixel *scratch,unsigned rows,RenderCache *cache,const Eva *e,
                const Calendar *c,EvaBlit blit,void *ctx) {
    render(scratch,rows,cache,e,c,blit,ctx,0);
}
void eva_render(Pixel *canvas,RenderCache *cache,const Eva *e,const Calendar *c) {
    eva_strips(canvas,LCD_H,cache,e,c,0,0);
}
