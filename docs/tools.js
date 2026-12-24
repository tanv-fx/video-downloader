/* ============================================================
   Your tools. The home page draws one card per entry.
   নতুন টুল যোগ করতে: নিচের পুরো { ... } ব্লকটা কপি করে, শেষ } এর পরে
   কমা দিয়ে বসান, তারপর নাম আর লিংকগুলো বদলে দিন।

   name    the tool's name
   line    one sentence: what it does
   icon    picture in this folder, square, 256 px or larger
   works   where it runs
   links   the buttons, first one is highlighted. label + url
   page    optional: a page or section with more about it
   ============================================================ */
const TOOLS = [
  {
    name: 'Video Downloader',
    line: 'Saves clips, music and photos from about 1,000 sites as files your editor opens.',
    icon: 'icon.png',
    works: 'Mac and Windows',
    links: [
      { label: 'Download for Mac', url: 'https://github.com/tanvirr0071/video-downloader/releases/latest/download/Video-Downloader-by-Tanvir-Mac.zip' },
      { label: 'Download for Windows', url: 'https://github.com/tanvirr0071/video-downloader/releases/latest/download/Video-Downloader-by-Tanvir-Windows.zip' }
    ],
    page: '#formats'
  }
];

/* The last card. Set to null to hide it. */
const NEXT = { name: 'The next tool', line: 'I’m building more for editors. Follow along to hear when one is ready.', label: 'Follow @tanv_fx', url: 'https://www.instagram.com/tanv_fx/' };
