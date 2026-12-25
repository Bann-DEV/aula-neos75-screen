// SPDX-License-Identifier: GPL-3.0-only
// macOS only. Run this program with stdout redirected to glyphs.h.
// clang -O2 -fobjc-arc -framework Foundation -framework CoreText -framework CoreGraphics make_glyphs.m -o make_glyphs
#import <Foundation/Foundation.h>
#import <CoreText/CoreText.h>
#import <CoreGraphics/CoreGraphics.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>

typedef struct {
    const char *id, *text, *font;
    int w, h, inkW, inkH, top;
    double stroke;
} Label;

#define JP "HiraMinProN-W6"
#define EN "HelveticaNeue-Bold"
#define NAME(k) "G_" #k
#define LABEL(k,t,f,w,h,s) {NAME(k), t, f, (w)+2, (h)+2, w,h,1,s}
#define DAY(k,w) LABEL(k,#k,EN,w,13,0.18)
#define DIGIT(n) {"G_NUM" #n,#n,EN,15,24,((n)==1 ? 9:13),18,3,0.42}
static const Label labels[] = {
    LABEL(CLOCK_JP,"現在の時間は",JP,146,26,0.65),
    LABEL(TIMER_JP,"活動限界まで",JP,146,26,0.65),
    LABEL(CLOCK_EN,"CURRENT TIME COUNTING:",EN,201,11,0),
    LABEL(TIMER_EN,"ACTIVE TIME REMAINING:",EN,201,11,0),
    LABEL(24H,"24H",EN,46,17,0.18),
    LABEL(AM,"AM",EN,37,17,0.18),
    LABEL(PM,"PM",EN,36,17,0.18),
    LABEL(LEFT,"あと",JP,44,20,0.6),
    LABEL(END,"終了",JP,44,20,0.6),
    LABEL(INTERNAL_JP,"内部",JP,56,30,0.7),
    LABEL(EXTERNAL_JP,"外部",JP,56,30,0.7),
    LABEL(INTERNAL_EN,"INTERNAL",EN,56,9,0.05),
    LABEL(EXTERNAL_EN,"EXTERNAL",EN,56,9,0.05),
    LABEL(POWER,"主電源供給",JP,74,14,0.35),
    LABEL(STOP,"STOP",EN,30,9,0.18),
    LABEL(SLOW,"SLOW",EN,33,9,0.18),
    LABEL(NORMAL,"NORMAL",EN,49,9,0.18),
    LABEL(RACING,"RACING",EN,43,9,0.18),
    LABEL(DANGER,"DANGER",EN,73,13,0.18),
    LABEL(EMERGENCY,"EMERGENCY",EN,73,9,0.18),
    DAY(SUN,35), DAY(MON,40), DAY(TUE,34), DAY(WED,40),
    DAY(THU,35), DAY(FRI,28), DAY(SAT,32),
    DIGIT(0), DIGIT(1), DIGIT(2), DIGIT(3), DIGIT(4),
    DIGIT(5), DIGIT(6), DIGIT(7), DIGIT(8), DIGIT(9),
    {NAME(DOT),".",EN,6,24,4,4,17,0},
    {NAME(PCT),"%",EN,19,24,17,19,2,0},
    {NAME(DASH),"-",EN,12,24,9,3,11,0},
};
#define COUNT (sizeof(labels) / sizeof(labels[0]))

static void require(bool ok, const char *which) {
    if (!ok) { fprintf(stderr,"Glyph build failed for %s\n",which); exit(1); }
}

// Draw the text outline at its final optical size, leaving space for the stroke.
static void draw(const Label *item, uint8_t *coverage) {
    NSString *s = [NSString stringWithUTF8String:item->text];
    NSString *fontName = [NSString stringWithUTF8String:item->font];
    CTFontRef font = CTFontCreateWithName((__bridge CFStringRef)fontName,100,NULL);
    NSAttributedString *a = [[NSAttributedString alloc] initWithString:s
        attributes:@{(__bridge NSString *)kCTFontAttributeName:(__bridge id)font}];
    CTLineRef line = CTLineCreateWithAttributedString((__bridge CFAttributedStringRef)a);
    CGMutablePathRef path = CGPathCreateMutable();
    CFArrayRef runs = CTLineGetGlyphRuns(line);
    for (CFIndex n = 0; n < CFArrayGetCount(runs); ++n) {
        CTRunRef run = CFArrayGetValueAtIndex(runs,n);
        CTFontRef face = CFDictionaryGetValue(CTRunGetAttributes(run),kCTFontAttributeName);
        for (CFIndex i=0; i<CTRunGetGlyphCount(run); ++i) {
            CGGlyph glyph;
            CGPoint point;
            CTRunGetGlyphs(run,CFRangeMake(i,1),&glyph);
            CTRunGetPositions(run,CFRangeMake(i,1),&point);
            require(glyph != 0,item->id);
            CGPathRef part = CTFontCreatePathForGlyph(face,glyph,NULL);
            if (part) {
                CGAffineTransform tr = CGAffineTransformMakeTranslation(point.x,point.y);
                CGPathAddPath(path,&tr,part);
                CGPathRelease(part);
            }
        }
    }
    CGRect b = CGPathGetPathBoundingBox(path);
    require(!CGRectIsEmpty(b),item->id);
    double sx = (item->inkW - item->stroke) / b.size.width;
    double sy = (item->inkH - item->stroke) / b.size.height;
    double tx = item->w/2.0 - sx*CGRectGetMidX(b);
    double ty = item->h - item->top - item->inkH/2.0 - sy*CGRectGetMidY(b);
    CGAffineTransform tr = CGAffineTransformMake(sx,0,0,sy,tx,ty);
    CGPathRef scaled = CGPathCreateCopyByTransformingPath(path,&tr);
    CGColorSpaceRef space = CGColorSpaceCreateDeviceGray();
    CGContextRef cg = CGBitmapContextCreate(coverage,item->w,item->h,8,item->w,space,(CGBitmapInfo)kCGImageAlphaNone);
    require(cg != NULL,item->id);
    CGContextSetShouldAntialias(cg,true);
    CGContextSetGrayFillColor(cg,1,1);
    CGContextSetGrayStrokeColor(cg,1,1);
    CGContextSetLineJoin(cg,kCGLineJoinRound);
    CGContextSetLineWidth(cg,item->stroke);
    CGContextAddPath(cg,scaled);
    CGContextDrawPath(cg,item->stroke ? kCGPathFillStroke : kCGPathFill);
    CGContextRelease(cg);
    CGColorSpaceRelease(space);
    CGPathRelease(scaled);
    CGPathRelease(path);
    CFRelease(line);
    CFRelease(font);
}

int main(void) {
    @autoreleasepool {
        uint8_t encoded[UINT16_MAX];
        unsigned offsets[COUNT], total=0;
        for (unsigned i=0; i<COUNT; ++i) {
            const Label *item = &labels[i];
            offsets[i]=total;
            int n=item->w*item->h;
            uint8_t *pixels=calloc((size_t)n,1);
            require(pixels != NULL && item->w<=255 && item->h<=255,item->id);
            draw(item,pixels);
            for (int p=0;p<n;++p) pixels[p]=(pixels[p]+8)/17;
            for (int p=0;p<n;) {
                int run=1;
                while (p+run<n && run<16 && pixels[p+run]==pixels[p]) ++run;
                require(total<sizeof(encoded),item->id);
                encoded[total++]=(uint8_t)((pixels[p]<<4)|(run-1));
                p+=run;
            }
            free(pixels);
        }
        puts("// Generated by make_glyphs.m. Each run is A4 | (length - 1).");
        puts("#ifndef EVA_GLYPHS_H\n#define EVA_GLYPHS_H\n#include <stdint.h>");
        puts("typedef struct { uint16_t off; uint8_t w,h; } Glyph;\nenum {");
        for (unsigned i=0;i<COUNT;++i) printf("    %s,\n",labels[i].id);
        puts("    G_COUNT\n};\nstatic const uint8_t glyph_data[] = {");
        for (unsigned i=0;i<total;++i)
            printf("%s0x%02x,%s",i%16 ? "" : "    ",encoded[i],i%16==15 ? "\n":"");
        puts("\n};\nstatic const Glyph glyphs[] = {");
        for (unsigned i=0;i<COUNT;++i)
            printf("    {%5u,%3d,%2d}, // %s\n",offsets[i],labels[i].w,labels[i].h,labels[i].id);
        puts("};\n#endif");
        fprintf(stderr,"%zu masks, %u bytes of run data\n",COUNT,total);
    }
    return 0;
}
