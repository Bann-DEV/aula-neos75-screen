// 按 coolmanman 的字符雨、ASCII 鱼缸提案重新绘制。小屏和桌面预览共用。
// 时间由调用者推进。每个场景不自行注册计时器或监听系统输入。
function createScreenScene(canvas, scene, palette, showClock) {
  "use strict";
  const g = canvas.getContext("2d", {alpha: false});
  const background = document.createElement("canvas");
  background.width = canvas.width = 480;
  background.height = canvas.height = 360;
  const b = background.getContext("2d");
  const mono = 'Consolas, "Cascadia Mono", Menlo, monospace';
  let seed = 715;
  const random = () => ((seed = Math.imul(seed, 48271) >>> 0) / 4294967296);
  let time = 0;
  const glow = (x, y, r, color) => {
    const grad = b.createRadialGradient(x, y, 1, x, y, r);
    grad.addColorStop(0, color);
    grad.addColorStop(1, "transparent");
    b.fillStyle = grad;
    b.fillRect(x-r, y-r, r*2, r*2);
  };
  const line = (points, color, width = 1) => {
    b.beginPath();
    for (const [x,y] of points) b.lineTo(x,y);
    b.strokeStyle = color;
    b.lineWidth = width;
    b.stroke();
  };

  function rain() {
    const [base, tint, head] = ({
      green: ["#020a06","#38fa80","#ebfff3"],
      amber: ["#0c0803","#ffab39","#fff7d7"],
      ice: ["#040912","#50d9ff","#effcff"]
    })[palette];
    b.fillStyle = base;
    b.fillRect(0,0,480,360);
    glow(213,154,300,tint+"19");
    for (let i=0; i<38; i++) glow(random()*480,random()*360,random()*24+6,tint+"17");
    const symbols = "0100110101010101ｦｱｲｴｵｶｷｸｹｺｻｼｽｾｿﾀﾁﾂﾃﾄﾆﾇﾈﾉﾊﾋﾌﾎﾒﾗﾘﾙﾚﾛﾜ0123456789≡:+*";
    const glyph = () => symbols[Math.floor(random()*symbols.length)];
    b.font = "14px " + mono;
    b.fillStyle = tint;
    b.filter = "blur(1.3px)";
    for (let x=0; x<30; x++) {
      const middle = random()*22;
      for (let r=0; r<23; r++) {
        b.globalAlpha = (0.04+random()*.18) * Math.max(0,1-Math.abs(r-middle)/11);
        b.fillText(glyph(),x*16+4,r*16+14);
      }
    }
    b.globalAlpha = 1;
    b.filter = "none";
    // Glyphs stay attached to their cells. Stagger the streams, changing only a few columns at a time.
    const columns = Array.from({length:30}, (_,i) => ({
      x: i*16, cells: Array.from({length:92},glyph), start: Math.floor(random()*42),
      step: 0.12 + random()*.17, offset: random()*.24, length: 6+Math.floor(random()*9),
      gap: 8+Math.floor(random()*14), brightness: .55+random()*.45
    }));
    const stamp = document.createElement("canvas");
    stamp.width = 16;
    stamp.height = 16;
    const pen = stamp.getContext("2d");
    pen.font = "bold 15px " + mono;
    pen.textAlign = "center";
    const stamps = new Map();
    function letter(symbol, lit) {
      const key = symbol + Number(lit);
      if (!stamps.has(key)) {
        pen.clearRect(0,0,16,16);
        pen.fillStyle = lit ? head : tint;
        pen.shadowColor = tint;
        pen.shadowBlur = lit ? 6 : 2;
        pen.fillText(symbol,8,13,15);
        const copy = document.createElement("canvas");
        copy.width = copy.height = 16;
        copy.getContext("2d").drawImage(stamp,0,0);
        stamps.set(key,copy);
      }
      return stamps.get(key);
    }
    return () => {
      for (const c of columns) {
        const period = 23+c.length+c.gap;
        const t = c.start + Math.floor((time + c.offset) / c.step);
        const lead = t % period;
        const phase = 23*(Math.floor(t/period)%4);
        for (let row=Math.max(0,lead-c.length+1); row<=Math.min(22,lead); row++) {
          const age = lead-row;
          g.globalAlpha = c.brightness * (age===0 ? 1 : age===1 ? .98 : age===2 ? .73
            : age<c.length*.55 ? .43 : age<c.length-2 ? .23 : .085);
          g.drawImage(letter(c.cells[phase+row],age===0),c.x,row*16);
        }
      }
      g.globalAlpha = 1;
    };
  }

  const food = [];
  let lastFeed = -24;
  function feed() {
    if (scene !== "aquarium" || time-lastFeed < 2) return;
    food.length = 0;
    lastFeed = time;
    for (let i=0; i<7; i++) {
      food.push({x: 146+i*31+random()*12, y: 111+random()*19, speed: 27+random()*18});
    }
  }
  function aquarium() {
    const [surface, deep, glint, plants, scales, coral] = ({
      coral: ["#08364b","#040d1d","#68e6f1","#38ccaa",
        ["#ffa285","#fbd471","#63ebdb","#87caFF","#ff90ac","#b1acff","#ffcf72"],"#fa947b"],
      blue: ["#102b56","#050a1e","#99cfff","#4282c7",
        ["#b6dfff","#65ddfe","#7facff","#87ecff","#75aafa","#b5baff","#aeeeff"],"#a190ff"],
      jade: ["#07342e","#02110f","#92fff2","#53de92",
        ["#99eec6","#dbf3a1","#69ffad","#7dffed","#a1dd7f","#e6feca","#6fe1c7"],"#94d676"],
      amber: ["#402410","#0d0811","#ffd899","#cc762e",
        ["#ffe1b3","#ffc464","#ff9d68","#fff1b2","#ffd094","#f9a185","#edbc69"],"#ff9260"]
    })[palette];
    const gradient = b.createLinearGradient(0,0,0,360);
    gradient.addColorStop(0,surface);
    gradient.addColorStop(.78,deep);
    gradient.addColorStop(1,"#02060f");
    b.fillStyle=gradient;
    b.fillRect(0,0,480,360);
    glow(195,-50,306,glint+"30");
    for (let k=0;k<10;k++) {
      const x=random()*540;
      const shaft=b.createLinearGradient(x,0,x-45,174);
      shaft.addColorStop(0,glint+"0d");
      shaft.addColorStop(1,glint+"00");
      b.fillStyle=shaft;
      b.beginPath();
      b.moveTo(x,0); b.lineTo(x+random()*31+5,0); b.lineTo(x-58,194); b.lineTo(x-116,194); b.fill();
    }
    b.textBaseline="middle";
    b.font="16px "+mono;
    for(let i=0;i<50;i++) {
      b.fillStyle=glint+(i%3 ? "93":"54");
      b.fillText(i%4 ? "~":"≈",10*i,17+Math.sin(i*.52)*1.8);
    }
    for (let i=0;i<126;i++) {
      b.fillStyle=glint+(i%4 ? "3b":"66");
      b.fillRect(Math.floor(random()*480),Math.floor(22+random()*311),i%3 ? 1:2,1);
    }
    // A shaded reef behind the foreground silhouettes.
    for (let i=0;i<80;i++) {
      const x=random()*480;
      const y=329-random()*23-17*Math.abs(Math.cos(x*.018));
      line([[x,338],[x+5,y+12],[x-5,y]],plants+"20",1+random()*3);
    }
    b.font="bold 15px "+mono;
    for (const [x,h] of [[13,5],[24,8],[40,6],[61,4],[96,3],[131,4],[149,3],[305,3],[360,5],[386,4],[426,6],[448,7],[462,5]]) {
      for (let i=0;i<h;i++) {
        b.fillStyle=plants+(i===h-1 ? "ed":"a1");
        b.fillText(i%2 ? "(":")",x+Math.sin(x+i*.7)*3,329-13*i);
      }
    }
    function branch(x,y,angle,length,level) {
      if (!level) return;
      const x2=x+Math.sin(angle)*length,y2=y-Math.cos(angle)*length;
      line([[x,y],[x2,y2]],coral+(level===1 ? "ea":"a0"),level*.8);
      branch(x2,y2,angle-.48,length*.74,level-1);
      branch(x2,y2,angle+.46,length*.68,level-1);
    }
    branch(75,337,-.1,18,5);
    branch(407,337,.12,16,5);
    for (let i=0;i<255;i++) {
      b.fillStyle=i%4===0 ? coral+"68":glint+"41";
      b.fillRect(Math.floor(random()*480),338+Math.floor(random()*15),1+i%5,1+i%2);
    }
    line([[0,338],[480,338]],glint+"54");

    const fish = [[74,123,33],[341,141,-25],[176,168,30],[44,207,-22],
      [282,222,26],[385,258,-32],[146,275,25]].map(([x,y,v],i) => ({
        x,y,home:y,vx:v,vy:0,dir:Math.sign(v),speed:Math.abs(v),size:[18,16,14,17,15,18,14][i]
      }));
    const digits = ["75557","26227","71747","71717","55711","74717","74757","71111","75757","75717"];
    function clock() {
      const d=new Date();
      const num=n=>String(n).padStart(2,"0");
      const text=num(d.getHours())+num(d.getMinutes());
      for(let i=0;i<4;i++) {
        const digit=digits[Number(text[i])];
        g.fillStyle="#f2fcffe0";
        for(let y=0;y<5;y++) for(let x=0;x<3;x++) {
          if (Number(digit[y]) & (4>>x)) g.fillRect(165+i*35+(i>1 ? 19:0)+x*9,53+y*9,8,8);
        }
      }
      g.fillStyle=coral; g.fillRect(236,63,7,7);g.fillRect(236,81,7,7);
    }
    function swim(f,i,dt) {
      const wave=time*.8+i*2.5;
      let vx=f.dir*f.speed,vy=(f.home+Math.sin(wave)*8-f.y)*1.2;
      const pellet=food[i];
      if (pellet) {
        const dx=pellet.x-f.x, dy=pellet.y-f.y, r=Math.max(1,Math.hypot(dx,dy));
        vx=dx/r*112; vy=dy/r*112;
        if (r<14) food[i]=null;
      }
      f.vx+=(vx-f.vx)*Math.min(1,dt*6);
      f.vy+=(vy-f.vy)*Math.min(1,dt*6);
      f.x+=f.vx*dt; f.y+=f.vy*dt;
      if (Math.abs(f.vx)>4) f.dir=Math.sign(f.vx);
      if (f.x<39 || f.x>441) {
        f.dir=f.x<39 ? 1:-1;
        f.vx=f.dir*f.speed;
        f.x=Math.min(441,Math.max(39,f.x));
      }
      const wag=Math.floor(time*3+i*.3)%2;
      const body=["(((°","((•","(°"][i%3];
      const tail=wag ? "><":"}‹";
      const glyph=f.dir>0 ? tail+body+">" : "<"+Array.from(body).reverse().join("").replaceAll("(",")")+(wag ? "><":"›{");
      g.fillStyle=scales[i];
      g.font="bold "+f.size+"px "+mono;
      g.fillText(glyph,Math.round(f.x),Math.round(f.y));
    }
    return dt => {
      g.textBaseline="middle";
      g.textAlign="center";
      if (showClock) clock();
      if (time-lastFeed>40) feed();
      g.fillStyle="#ffdc87";
      for (const pellet of food) if (pellet) {
        pellet.y+=dt*pellet.speed;
        if (pellet.y<302) g.fillRect(Math.round(pellet.x),Math.round(pellet.y),4,4);
      }
      if (time-lastFeed>4) food.length=0;
      fish.forEach((f,i)=>swim(f,i,dt));
      g.font="bold 15px "+mono;
      g.fillStyle=coral;
      g.fillText("Y  (°..°)  Y",240+Math.round(28*Math.sin(time*.42)),328);
      g.font="12px "+mono;
      g.fillStyle=glint+"b8";
      for (let i=0;i<5;i++) {
        const y=292-(time*(15+i*2)+i*103)%252;
        const x=(i%2 ? 48:428)+10*Math.sin(i+y*.05);
        g.fillText(i%2 ? "°":"○",Math.round(x),Math.round(y));
      }
    };
  }
  const draw = scene==="rain" ? rain() : aquarium();
  function advance(dt) {
    time+=dt;
    g.drawImage(background,0,0);
    draw(dt);
  }
  advance(0);
  return {advance,feed};
}
