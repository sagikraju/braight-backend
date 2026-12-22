/*
 * brAIght "AIssist" -- the help assistant that sits at the right edge of every page.
 *
 * One script, added to a page with:  <script src="assistant.js?v=1" defer></script>
 * It adds the launcher ("ASK AIssist / ask anything?") and the chat panel by itself.
 *
 * How it answers (no outside AI service, so nothing a child types is sent anywhere):
 *   - questions about the website and the courses are answered from the notes below, and from the live
 *     course list (GET /api/public/catalog) so that prices and "free" are always today's;
 *   - questions on the allowed topics with no ready answer get a short list of trusted official links;
 *   - everything else gets the "I'm sorry, I cannot answer this question..." message.
 * To teach it something new, add an entry to NOTES. Each entry has:
 *   k    keywords. "two words" = a phrase (strong), one word = normal, "~word" = weak. A match needs a score of 3.
 *   need (optional) at least one of these words must be in the question.
 *   a    the answer (HTML), or a function returning HTML or a Promise of HTML.
 *   q    (optional) a short question to show as a follow-up button.   f  (optional) ids of follow-up entries.
 */
(function () {
  'use strict';
  if (window.__aissist || document.documentElement.hasAttribute('data-no-aissist')) return;
  window.__aissist = true;

  var API_BASE = 'https://braight-backend.onrender.com';
  var STORE = 'braight_aissist';
  var TOPICS = 'Website features, courses offered, CBSE curriculum, Government notifications on the CBSE website, Python, Gen AI, Social media safety, Safe AI usage and Sustainability';

  /* ------------------------------------------------------------------ small helpers */
  function esc(s) {
    return String(s == null ? '' : s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#039;');
  }
  function X(url, label) { return '<a href="' + url + '" target="_blank" rel="noopener noreferrer">' + label + '</a>'; }   // outside link
  function P(page, label) { return '<a href="' + page + '">' + label + '</a>'; }                                         // our own page

  var LINKS = {
    cbseCirc: X('https://www.cbseacademic.nic.in/circulars.html', 'CBSE Academic: circulars and notifications'),
    cbseExam: X('https://www.cbse.gov.in/cbsenew/examination_circular.html', 'CBSE: examination circulars (date sheets, results)'),
    cbseHome: X('https://www.cbse.gov.in/', 'cbse.gov.in'),
    ncert: X('https://ncert.nic.in/', 'NCERT (textbooks and syllabus)'),
    pyGuide: X('https://wiki.python.org/moin/BeginnersGuide', "Python Beginner's Guide"),
    pyTut: X('https://docs.python.org/3/tutorial/index.html', 'The official Python Tutorial'),
    indiaAI: X('https://indiaai.gov.in/', 'IndiaAI portal'),
    claudePrompt: X('https://docs.claude.com/en/docs/build-with-claude/prompt-engineering/overview', 'Prompting guide'),
    cyber: X('https://cybercrime.gov.in/', 'National Cyber Crime Reporting Portal'),
    childline: X('https://www.childlineindia.org/', 'CHILDLINE 1098'),
    bee: X('https://beeindia.gov.in/', 'Bureau of Energy Efficiency (star labels)'),
    sdg: X('https://sdgs.un.org/goals', 'The 17 UN Sustainable Development Goals'),
    mail: '<a href="mailto:info@braight.in">info@braight.in</a>'
  };

  /* ------------------------------------------------------------------ the notes */
  var NOTES = [
    /* ---------- the website ---------- */
    { id: 'about', q: 'What is brAIght?', k: ['what is braight', 'about braight', 'who are you', 'what do you do', 'what is this website', 'tell me about braight', 'who runs', 'founder', 'who started', '~braight', '~website', '~site'],
      a: '<p><b>brAIght</b> is a Hyderabad venture that teaches <b>safe, smart AI for teens</b>, and runs a hands-on Data &amp; AI programme for freshers and job seekers. It was founded by Krishna Raju.</p><p>You can read more on ' + P('AboutUs.html', 'About us') + ', take the quick tour on the ' + P('index.html', 'home page') + ', or write to ' + LINKS.mail + '.</p>', f: ['tracks', 'features'] },
    { id: 'tracks', q: 'Who is brAIght for?', k: ['who is it for', 'who can join', 'who can use', 'for students', 'for freshers', 'job seeker', 'schools and students', 'freshers and job seekers', 'which track', 'who is braight for'],
      a: '<p>There are two tracks:</p><ul><li><b>Schools &amp; Students</b>: safe AI learning, CBSE-aligned guides, games and tools for school students.</li><li><b>Freshers &amp; Job Seekers</b>: a hands-on Data &amp; AI programme, with no prior AI experience needed.</li></ul><p>Pick yours on the ' + P('index.html', 'home page') + '.</p>' },
    { id: 'freshers', q: 'Tell me about the freshers programme', k: ['freshers program', 'freshers programme', 'fresher program', 'job seekers program', 'data and ai program', 'cohort', 'portfolio project', '8 weekly sessions', 'how long is the program', 'program duration', 'programme duration', 'sessions'], need: ['fresher', 'job', 'program', 'programme', 'cohort', 'portfolio', 'session'],
      a: '<p>The <b>Data &amp; AI programme for freshers and job seekers</b> is hands-on and project-based: <b>8 weekly sessions</b> of 60 to 90 minutes. You analyse real datasets with Python, visualise patterns, build simple predictive models and generate insights with Claude and Generative AI.</p><p>Projects use real sustainability data (energy, water, climate and air), and everyone leaves with one complete, portfolio-ready project. No prior AI experience is needed. To apply, use the Apply page or write to ' + LINKS.mail + '.</p>' },
    { id: 'schools', q: 'Can my school work with brAIght?', k: ['for my school', 'school partnership', 'school program', 'school programme', 'schools pilot', 'pilot program', 'pilot programme', 'for teachers', 'principal', 'school enquiry', 'bring braight'], need: ['school', 'teacher', 'principal', 'pilot'],
      a: '<p>Yes. brAIght works with schools to bring safe AI education to students. To talk about a programme for your school, write to ' + LINKS.mail + ' and tell us your school, the classes and the number of students.</p>' },
    { id: 'signup', q: 'How do I sign up?', k: ['sign up', 'signup', 'register', 'create account', 'create an account', 'new account', 'new user', 'join braight', 'how do i join', 'registration'],
      a: '<p>Press <b>Login</b> at the top right, then <b>Sign Up</b> under the form (or go straight to ' + P('NewUser.html', 'the sign-up page') + '). Choose a username and a strong password: at least <b>8 characters</b>, with at least <b>one capital letter</b> and <b>one special character</b> such as ! @ # $ %. Then log in.</p>', f: ['login', 'password'] },
    { id: 'login', q: 'How do I log in?', k: ['how do i log in', 'log in', 'login', 'sign in', 'cannot login', "can't login", 'unable to login', 'login problem'], need: ['log', 'login', 'sign'],
      a: '<p>Press <b>Login</b> at the top right of any page and enter your username and password. You will land on your workspace (students and job seekers each have their own). If it does not work, check capital letters in your password, or use <b>Forgot Password?</b> under the form.</p>', f: ['forgot'] },
    { id: 'forgot', q: 'I forgot my password', k: ['forgot password', 'forgot my password', 'reset password', 'change password', 'lost password', 'password reset', 'new password', 'cannot remember password', 'reset my password', 'change my password', 'forgot my password', 'i forgot'],
      a: '<p>On the ' + P('Login.html', 'Login page') + ', press <b>Forgot Password?</b>, type your username, and we email a reset link to the address on your account. If you know your password and just want a new one, use <b>Change Password</b> on the same page.</p>' },
    { id: 'password', q: 'What makes a strong password?', k: ['password rule', 'password rules', 'strong password', 'password requirement', 'password must', 'safe password', 'good password'],
      a: '<p>On brAIght a password needs at least <b>8 characters</b>, <b>one capital letter</b> and <b>one special character</b> (! @ # $ %). Longer is better, and never use your name or birthday. Try the ' + P('SafePasswords.html', 'Safe passwords tool') + ' (after you log in) to build one.</p>' },
    { id: 'timeout', k: ['logged out', 'log out automatically', 'session expired', 'idle', 'time out', 'timeout', 'why was i logged out', 'logout automatically'],
      a: '<p>For your safety, brAIght logs you out after <b>3 minutes without activity</b>, so someone else cannot use your account if you walk away. Just log in again.</p>' },
    { id: 'features', q: 'What can I do on the website?', k: ['website feature', 'features', 'what can i do', 'what is on the website', 'what does the website have', 'menu', 'sections', 'pages on the website', 'my workspace', 'workspace', 'sidebar'],
      a: '<p>After you log in, your <b>workspace</b> has a menu with:</p><ul><li><b>My Learning</b>: courses and guides, with audio for some</li><li><b>My Tasks</b>: plan your day, even by voice</li><li><b>My Payments</b> and <b>My Subscriptions</b></li><li><b>My Documents</b>: keep your resume and certificates</li><li><b>My Tools</b>: Safe AI checker, Safe passwords, Daily phrase translator, Excel insights</li><li><b>My Games</b> (students) and <b>Learning is Fun</b> (Grades 7 and 8)</li></ul><p>Anyone can also read <b>Data Insights</b> and <b>About us</b>.</p>', f: ['learning', 'tasks', 'tools'] },
    { id: 'learning', q: 'How does My Learning work?', k: ['my learning', 'how do i take a course', 'start a course', 'open a course', 'buy a course', 'enrol', 'enroll', 'cart', 'save a course', 'audiobook', 'audio book', 'listen to course', 'lesson'],
      a: '<p>Open <b>My Learning</b>, browse the courses, and <b>save</b> the ones you like or add them to your <b>cart</b>. Once you have paid, press Open to learn at your own pace. The site remembers the lessons you finished and where to resume. Some courses also come with audio narration so you can listen.</p><p>Ask me <i>"What courses are available?"</i> to see today\'s list and prices.</p>' },
    { id: 'payments', q: 'How do I pay for a course?', k: ['my payments', 'how do i pay', 'payment', 'pay for', 'checkout', 'order', 'receipt', 'refund', 'upi'], need: ['pay', 'payment', 'checkout', 'order', 'receipt', 'refund', 'upi'],
      a: '<p>Add the course to your cart on <b>My Learning</b>, then go to <b>My Payments</b> to review your cart and pay. The amount always comes from the course price shown on our servers. Paid courses then appear in <b>My Subscriptions</b>. For a payment problem, write to ' + LINKS.mail + ' with your username.</p>' },
    { id: 'subs', k: ['my subscriptions', 'subscription', 'subscribed', 'what have i bought', 'my products', 'where is my course'],
      a: '<p><b>My Subscriptions</b> lists everything you have subscribed to or paid for, with a button to open it.</p>' },
    { id: 'docs', q: 'Where can I keep my documents?', k: ['my documents', 'upload resume', 'upload my resume', 'upload certificate', 'upload document', 'store documents', 'upload cv'],
      a: '<p><b>My Documents</b> lets you upload your resume or certificates and view them whenever you need. Only you can see them in your account.</p>' },
    { id: 'tools', q: 'What tools are there?', k: ['my tools', 'tools', 'what tools', 'which tools', 'any tools', 'tool available', 'tools are there', 'safe ai checker', 'safe password tool', 'daily phrase', 'phrase translator', 'excel insights', 'excel tool', 'csv'],
      a: '<p><b>My Tools</b> has handy tools to use alongside your learning:</p><ul><li>' + P('SafeAIChecker.html', 'Safe AI checker') + ': is my AI prompt safe to send?</li><li>' + P('SafePasswords.html', 'Safe passwords') + ': build a strong password</li><li>' + P('DailyPhraseTranslator.html', 'Daily phrase translator') + ': 25 everyday English sentences with translations</li><li><b>Excel insights</b>: choose an Excel or CSV file and get key findings in plain English, with charts</li></ul><p>You need to be logged in to open them.</p>' },
    { id: 'games', q: 'What games are there?', k: ['my games', 'games', 'game', 'flash card', 'flash cards', 'flashcard', 'sudoku', 'queens', 'puzzle', 'play'], need: ['game', 'flash', 'sudoku', 'queens', 'puzzle', 'play'],
      a: '<p><b>My Games</b> (for students) has brain-warm-up games, including <b>Flash Cards</b>, <b>Sudoku</b> and <b>Queens</b>. You get a fresh puzzle every time you open a game.</p><p>For maths, science and logic fun, also visit <b>Learning is Fun</b>.</p>' },
    { id: 'fun', q: 'What is Learning is Fun?', k: ['learning is fun', 'learn is fun', 'fun zone', 'zones', 'interactive page', 'quiz'], need: ['fun', 'zone', 'quiz', 'interactive'],
      a: '<p><b>Learning is Fun</b> is an interactive page for Grades 7 and 8 with five zones: maths and logic puzzles, science and why-questions, AI and tech, study skills, and <b>Save water &amp; electricity</b>. Find it on the student workspace, under "Take a break".</p>' },
    { id: 'tasks', q: 'How do tasks and reminders work?', k: ['my task', 'add a task', 'create a task', 'task', 'tasks work', 'reminder', 'to do list', 'todo', 'plan my day', 'popup', 'pop up'], need: ['task', 'reminder', 'todo', 'plan', 'popup'],
      a: '<p>On <b>My Tasks</b> you can add a task for today or up to 90 days ahead and tick it off when done. On days when you have tasks, a pop-up reminds you when you log in.</p><p>You can also press <b>Voice task</b> and say, for example, <i>"New task for 25 Dec, finish lesson 2"</i>. It is saved as text and as a voice note that you can play from the reminder pop-up.</p>', f: ['voice'] },
    { id: 'voice', q: 'How does Voice task work?', k: ['voice task', 'voice note', 'record', 'recording', 'speak a task', 'microphone', 'mic'],
      a: '<p>On <b>My Tasks</b>, press <b>Voice task</b> then <b>Record</b> and say <i>"New task for &lt;day&gt;, &lt;what to do&gt;"</i>, for example <i>"New task for 25 Dec, finish lesson 2"</i>. Check the day and text we heard, fix anything, then save. Your browser will ask to use the microphone. Voice notes can be up to 90 seconds.</p>' },
    { id: 'insights', q: 'What are Data Insights?', k: ['data insights', 'insights', 'school fees', 'fee structure', 'hyderabad schools', 'school education trends'],
      a: '<p>' + P('insights.html', 'Data Insights') + ' is a sourced snapshot of fees, fee regulation and trends in Hyderabad school education for Grades 8 to 12, written for parents and school managements.</p>' },
    { id: 'tour', k: ['quick tour', 'tour', 'slideshow', 'walkthrough', 'demo', 'show me around'],
      a: '<p>The quick tour is a short slideshow on the ' + P('index.html', 'home page') + ' that walks through what brAIght offers.</p>' },
    { id: 'contact', q: 'How do I contact brAIght?', k: ['contact you', 'contact braight', 'how do i contact', 'contact', 'email', 'phone number', 'reach you', 'support', 'help desk', 'complaint', 'feedback', 'talk to someone', 'talk to a person', 'address'], need: ['contact', 'email', 'phone', 'reach', 'support', 'complaint', 'feedback', 'talk', 'address'],
      a: '<p>Write to ' + LINKS.mail + '. We are based in Hyderabad, India.</p>' },
    { id: 'privacy', k: ['is my data safe', 'privacy', 'who can see my', 'do you store', 'is this chat private', 'my information'], need: ['privacy', 'data', 'private', 'store', 'information', 'see'],
      a: '<p>Your documents and tasks are only visible to you. This chat runs in your browser: what you type here is not sent to any AI service or saved by us. Still, please <b>never type passwords, OTPs, phone numbers or addresses</b> into any chat.</p>' },

    /* ---------- courses (answered from the live list) ---------- */
    { id: 'courses', q: 'What courses are available?', k: ['courses', 'course', 'courses available', 'what courses', 'which courses', 'courses offered', 'what do you offer', 'what can i learn', 'catalog', 'catalogue', 'available courses', 'free', 'paid', 'price', 'cost', 'how much', 'fee', 'fees', 'charges', 'learning path', 'guides', 'guide', '~learn', '~offer'],
      need: ['course', 'learn', 'offer', 'free', 'paid', 'price', 'cost', 'much', 'fee', 'charge', 'guide', 'catalog', 'catalogue', 'subscribe'],
      a: function (q, qs) { return courseAnswer(q, qs); }, f: ['learning', 'payments'] },

    /* ---------- CBSE curriculum ---------- */
    { id: 'g8', q: 'Important chapters in Grade 8 CBSE AI?', k: ['grade 8', 'class 8', '8th class', '8th grade', 'class viii', 'grade eight', '~chapter', '~important', '~ai', '~curriculum', '~syllabus', '~topic'], need: ['ai', 'artificial', 'computational', 'ct'],
      a: '<p><b>CBSE Class 8: Computational Thinking and AI</b> is planned as 100 hours: <b>40</b> advanced computational thinking, <b>20</b> introductory AI, and <b>40</b> for two projects.</p><p><b>Chapters and topics to focus on:</b></p><ul><li>The <b>six skills of computational thinking</b>: decomposition, pattern recognition, abstraction, algorithm design, data analysis, troubleshooting</li><li>Computational thinking with your Maths book, and <b>number systems and binary</b></li><li><b>What is AI?</b> and the <b>AI project lifecycle</b> (define the problem, collect data, build and train, evaluate, deploy, monitor)</li><li><b>Data</b>, the fuel of AI, and <b>data and fairness (bias)</b></li><li><b>AI around us</b>: applications, and trying <b>no-code AI tools</b></li><li><b>Ethics and responsible AI</b>: privacy, bias, misinformation, accountability</li><li>Your <b>two interdisciplinary projects</b> (20 hours each)</li></ul><p>Assessment mixes tests, practical work, projects, reflective journals and discussions. Our <b>CBSE Grade 8 AI</b> guide on My Learning covers all of this with a 10-week study plan. Check with your teacher for your school\'s exact plan.</p>', f: ['g7', 'assess'] },
    { id: 'g7', q: 'Important chapters in Grade 7 CBSE AI?', k: ['grade 7', 'class 7', '7th class', '7th grade', 'class vii', 'grade seven', '~chapter', '~important', '~ai', '~curriculum', '~syllabus', '~topic'], need: ['ai', 'artificial', 'computational', 'ct'],
      a: '<p><b>CBSE Class 7: Computational Thinking and AI</b> is also 100 hours: <b>40</b> computational thinking (Part 1, following your Maths book), <b>20</b> introductory AI (Part 2, four chapters), and <b>40</b> for two projects.</p><p><b>Topics to focus on:</b></p><ul><li>The six skills of computational thinking, and worked puzzles</li><li><b>Binary</b>: how computers store information</li><li><b>AI domains and applications</b>: Data Science, Computer Vision, Natural Language Processing; how AI makes predictions</li><li><b>AI in industries</b> and its benefits</li><li><b>Data visualisation and analysis</b>: reading data honestly</li><li><b>Ethics and AI bias</b>, using AI responsibly, digital citizenship</li><li>Two projects</li></ul><p>Our <b>CBSE Grade 7 AI</b> guide on My Learning covers these with a 10-week plan.</p>', f: ['g8'] },
    { id: 'ct', q: 'What is computational thinking?', k: ['computational thinking', 'decomposition', 'abstraction', 'pattern recognition', 'algorithm design'],
      a: '<p><b>Computational thinking</b> is solving problems in steps that a person or a computer can follow. It has six skills: <b>decomposition</b> (break a big problem into parts), <b>pattern recognition</b>, <b>abstraction</b> (keep what matters), <b>algorithm design</b> (clear step-by-step instructions), <b>data analysis</b> and <b>troubleshooting</b>. Example: planning a class trip means splitting it into transport, food, budget and schedule.</p>' },
    { id: 'lifecycle', k: ['ai project lifecycle', 'project cycle', 'ai life cycle', 'stages of ai project', 'steps of an ai project'],
      a: '<p>The AI project lifecycle has six stages: <b>1.</b> define the problem, <b>2.</b> collect and prepare data, <b>3.</b> build and train a model, <b>4.</b> evaluate and refine, <b>5.</b> deploy, <b>6.</b> monitor and maintain. For your own projects the short version is: define the problem, collect data, test AI tools, reflect and improve.</p>' },
    { id: 'assess', q: 'How is the CBSE AI subject assessed?', k: ['how is ai assessed', 'assessment', 'assessed', 'marks', 'exam pattern', 'evaluation', 'grading', 'internal assessment'], need: ['ai', 'cbse', 'computational', 'class', 'grade'],
      a: '<p>The CBSE AI and computational thinking curriculum favours understanding over memorising. It mixes <b>written tests</b>, <b>practical work</b> with no-code tools, <b>thematic projects</b>, <b>reflective journals</b>, <b>group discussions</b> and <b>teacher observation</b>. For the official marking scheme of your class, read the latest circulars at ' + LINKS.cbseCirc + '.</p>' },
    { id: 'cbse', q: 'Where can I find the CBSE syllabus?', k: ['cbse', 'ncert', 'syllabus', 'curriculum', 'textbook', 'textbooks', 'cbse class', 'cbse grade', 'board', 'cbse board'], need: ['cbse', 'ncert', 'syllabus', 'curriculum', 'textbook'],
      a: '<p>For the official <b>CBSE syllabus and curriculum</b> use the CBSE Academic site: ' + LINKS.cbseCirc + '. Textbooks are free on ' + LINKS.ncert + '.</p><p>For AI and computational thinking in Classes 7 and 8, see our guides on <b>My Learning</b>. Ask me <i>"Important chapters in Grade 8 CBSE AI?"</i>.</p>', f: ['g8', 'cbsenews'] },
    { id: 'cbsenews', q: 'Where are the latest CBSE circulars?', k: ['circular', 'circulars', 'notification', 'notifications', 'cbse notification', 'cbse circular', 'cbse news', 'latest cbse', 'cbse website', 'date sheet', 'datesheet', 'exam date', 'cbse result', 'cbse results', 'board exam', 'government notification', 'announcement', 'cbse notice', 'public notice', 'new rule', 'new rules'], need: ['cbse', 'circular', 'notification', 'datesheet', 'board', 'notice', 'government'],
      a: '<p>I cannot read the CBSE website live, so here are the official pages to check for the newest items:</p><ul><li>' + LINKS.cbseCirc + ': academic circulars and notifications, listed by year</li><li>' + LINKS.cbseExam + '</li><li>The CBSE home page: ' + LINKS.cbseHome + '</li></ul><p>Always rely on these official pages for dates, rules and results.</p>' },

    /* ---------- Python ---------- */
    { id: 'py-what', q: 'What is Python?', k: ['what is python', 'why python', 'why learn python', 'python used for', 'is python easy', 'python career', 'python in demand', 'python'],
      a: '<p><b>Python</b> is a beginner-friendly programming language with simple, readable code. It is used for websites, automation, data analysis and AI, which is why it is in such demand. You can build your first useful programs within days.</p><p>Start with our <b>Python for Starters</b> guide on My Learning, or the ' + LINKS.pyGuide + '.</p>', f: ['py-setup', 'py-first'] },
    { id: 'py-setup', q: 'How do I install Python?', k: ['install python', 'download python', 'set up python', 'setup python', 'python setup', 'python installation', 'ide', 'thonny', 'idle', 'jupyter', 'colab'],
      a: '<p>Download Python from python.org (choose the latest 3.x for your system) and tick <b>"Add Python to PATH"</b> on Windows. Beginners can write code in <b>IDLE</b> (comes with Python) or <b>Thonny</b>. No install? Many free websites let you run Python in the browser. See the ' + LINKS.pyGuide + ' for tested options.</p>' },
    { id: 'py-first', q: 'How do I write my first Python program?', k: ['first python program', 'hello world', 'print', 'first program', 'write a program', 'python example', 'python code'],
      a: '<p>Type this and run it:</p><p><code>print("Hello, world!")</code></p><p>Then try input: <code>name = input("Your name? ")</code> followed by <code>print("Hi", name)</code>. Practise with small programs like a number guessing game.</p>' },
    { id: 'py-vars', k: ['variable', 'variables', 'data type', 'data types', 'string', 'integer', 'float', 'boolean', 'int'], need: ['python', 'variable', 'type', 'string', 'integer', 'float', 'boolean', 'int', 'code'],
      a: '<p>A <b>variable</b> is a named box that holds a value: <code>age = 14</code>, <code>name = "Asha"</code>, <code>pi = 3.14</code>, <code>done = True</code>. Main types: <b>int</b> (whole numbers), <b>float</b> (decimals), <b>str</b> (text) and <b>bool</b> (True or False). Check a type with <code>type(age)</code>.</p>' },
    { id: 'py-loops', k: ['loop', 'loops', 'for loop', 'while loop', 'repeat', 'iteration', 'if else', 'if statement', 'condition', 'conditional'], need: ['python', 'loop', 'if', 'else', 'condition', 'code', 'for', 'while'],
      a: '<p><b>Loops</b> repeat work: <code>for i in range(5):</code> then an indented <code>print(i)</code> prints 0 to 4. <code>while</code> repeats until a condition becomes false. <b>if / elif / else</b> choose between paths: <code>if score &gt;= 40:</code> then <code>print("Pass")</code>. In Python, the <b>indentation</b> (4 spaces) is part of the syntax.</p>' },
    { id: 'py-func', k: ['function', 'functions', 'def', 'return value', 'parameter', 'argument'], need: ['python', 'function', 'def', 'code', 'parameter', 'argument'],
      a: '<p>A <b>function</b> is a reusable block of code: <code>def area(r):</code> then an indented <code>return 3.14 * r * r</code>. Call it with <code>area(5)</code>. Functions keep programs short and easy to fix.</p>' },
    { id: 'py-coll', k: ['list', 'lists', 'dictionary', 'dict', 'tuple', 'set', 'array', 'data structure', 'data structures'], need: ['python', 'list', 'dictionary', 'dict', 'tuple', 'array', 'code', 'structure'],
      a: '<p>A <b>list</b> holds items in order: <code>marks = [78, 91, 65]</code>, and <code>marks[0]</code> is 78. A <b>dictionary</b> stores pairs: <code>{"name": "Asha", "age": 14}</code>, and <code>d["name"]</code> gives "Asha". Use lists for sequences and dictionaries for look-ups.</p>' },
    { id: 'py-bugs', k: ['error', 'errors', 'bug', 'bugs', 'debug', 'debugging', 'syntaxerror', 'traceback', 'indentationerror', 'nameerror', 'my code is not working', 'code not working'], need: ['python', 'code', 'error', 'bug', 'debug', 'program'],
      a: '<p>Read the <b>last line</b> of the error: it names the problem and the line number. Common beginner mistakes: forgetting a <b>colon</b> after <code>if</code>/<code>for</code>/<code>def</code>, wrong <b>indentation</b>, mismatched quotes or brackets, using a variable before creating it (NameError), and mixing text and numbers (use <code>int()</code> or <code>str()</code>). Test small pieces, and use <code>print()</code> to see values.</p>' },
    { id: 'py-proj', q: 'Python project ideas?', k: ['project idea', 'project ideas', 'python project', 'mini project', 'practice python', 'number guessing', 'what to build', 'roadmap', 'how to learn python'], need: ['python', 'project', 'practice', 'build', 'roadmap', 'learn'],
      a: '<p>Good first projects: a <b>number guessing game</b>, a <b>quiz</b>, a <b>unit converter</b>, a <b>to-do list</b>, and a <b>water or electricity bill calculator</b>. Then try reading a CSV file and charting it. Our <b>Python for Starters</b> guide has an 8-week roadmap and a guessing-game walkthrough.</p>' },

    /* ---------- Generative AI ---------- */
    { id: 'ga-what', q: 'What is Generative AI?', k: ['what is generative ai', 'what is gen ai', 'generative ai', 'gen ai', 'genai', 'what is chatgpt', 'chatgpt', 'llm', 'large language model', 'ai chatbot'],
      a: '<p><b>Generative AI</b> creates new content (text, images, code, audio) by learning patterns from huge amounts of examples. Chatbots such as ChatGPT, Claude and Gemini are built on <b>large language models</b>, which predict the next word again and again to form an answer.</p><p>It is powerful but can be wrong, so always check important facts. Our <b>Generative AI for Starters</b> guide explains it simply, and the ' + LINKS.indiaAI + ' has more.</p>', f: ['ga-prompt', 'ga-safe'] },
    { id: 'ga-prompt', q: 'How do I write a good prompt?', k: ['prompt', 'prompts', 'prompting', 'prompt engineering', 'how to ask ai', 'write a good prompt', 'better answers from ai'],
      a: '<p>A good <b>prompt</b> is clear and specific. Say <b>who you are</b>, <b>what you want</b>, the <b>format</b> (a table, five bullet points) and any <b>limits</b> (for a Class 8 student, under 100 words). Give an example if you can, and follow up to improve the answer. Never include personal data. More tips: ' + LINKS.claudePrompt + '.</p>' },
    { id: 'ga-how', k: ['how does ai work', 'how does generative ai work', 'how do chatbots work', 'training data', 'neural network', 'machine learning', 'deep learning', 'ai vs machine learning', 'what is machine learning', 'what is ai', 'artificial intelligence'],
      a: '<p><b>AI</b> is software that does tasks needing human-like skills. <b>Machine learning</b> is AI that learns patterns from data instead of following fixed rules, and <b>deep learning</b> uses many-layered neural networks. <b>Generative AI</b> is deep learning that creates new content. Quality depends on data: <i>garbage in, garbage out</i>.</p>' },
    { id: 'ga-hall', k: ['hallucination', 'hallucinate', 'ai wrong', 'ai lies', 'ai makes mistakes', 'is ai always right', 'can i trust ai', 'fact check', 'ai accuracy', 'verify ai'],
      a: '<p>AI can <b>"hallucinate"</b>: it sounds confident while being wrong or inventing sources. Check important facts in a trusted source, ask it to show its reasoning, and never rely on it alone for health, legal or exam answers.</p>' },
    { id: 'ga-career', k: ['ai jobs', 'ai career', 'future of ai', 'will ai take jobs', 'learn ai for jobs', 'careers in ai'],
      a: '<p>Employers value people who can <b>use AI well</b> and show real projects. A strong start is Python, basic data analysis, and clear prompting, plus a portfolio project. That is the idea behind our freshers programme. Ask me about it.</p>' },

    /* ---------- Social media safety ---------- */
    { id: 'sm-basics', q: 'How do I stay safe on social media?', k: ['social media', 'social media safety', 'stay safe online', 'online safety', 'internet safety', 'instagram', 'snapchat', 'whatsapp', 'facebook', 'youtube', 'safe online', 'safety tips'],
      a: '<p><b>Social media safety basics:</b></p><ul><li>Set accounts to <b>private</b> and accept only people you know</li><li>Never share your <b>address, school, phone number, OTPs or passwords</b></li><li>Use a <b>strong, different password</b> for each account</li><li>Think before posting: <b>the internet remembers</b></li><li>Do not click unknown links or "free gift" offers</li><li>Tell a trusted adult if something feels wrong</li></ul>', f: ['sm-bully', 'sm-report'] },
    { id: 'sm-bully', q: 'What if I am being cyberbullied?', k: ['cyberbullying', 'cyber bullying', 'cyberbully', 'bullied online', 'bullying me', 'bullying online', 'bullied me', 'being bullied', 'bullying', 'harassment', 'someone is troubling me', 'threatening', 'blackmail', 'trolls'],
      a: '<p>It is <b>not your fault</b>. Do not reply. <b>Take screenshots</b>, <b>block and report</b> the account on the app, and <b>tell a trusted adult</b> (a parent or teacher) straight away. If you are being threatened or blackmailed, do not give in or pay: report it at ' + LINKS.cyber + ' or call <b>1930</b>. A child who needs help can call ' + LINKS.childline + ' (free, 24 hours).</p>' },
    { id: 'sm-strangers', k: ['stranger', 'strangers', 'unknown person', 'friend request', 'online friend', 'grooming', 'meet someone', 'asking for photos', 'send photo', 'private pictures', 'unsafe contact'],
      a: '<p>Treat online-only "friends" as <b>strangers</b>. Never meet them alone and never send photos, videos or personal details, even if they seem kind or ask you to keep it secret. If anyone asks for private pictures or secrecy, stop replying, save the evidence, and tell a trusted adult. You can also call ' + LINKS.childline + ' or report at ' + LINKS.cyber + '.</p>' },
    { id: 'sm-scam', k: ['scam', 'scams', 'phishing', 'fraud', 'fake link', 'fake message', 'otp', 'hacked', 'hacker', 'account hacked', 'lottery', 'fake offer', 'spam'],
      a: '<p><b>Spot scams:</b> urgent messages, prizes you never entered, requests for <b>OTPs, PINs or passwords</b>, and links from unknown senders. Real banks and apps never ask for your OTP. If you are hacked, change your password, log out of other devices, and tell an adult. For online fraud call <b>1930</b> or report at ' + LINKS.cyber + '.</p>' },
    { id: 'sm-report', q: 'Where do I report online crime?', k: ['report cybercrime', 'report cyber crime', 'cyber crime', 'cybercrime', 'where to report', 'helpline', '1930', '1098', 'complaint online'],
      a: '<p>In India: report cybercrime at the ' + LINKS.cyber + ' or call the helpline <b>1930</b> (financial fraud). Children can call ' + LINKS.childline + '. If someone is in immediate danger, call the police on 112.</p>' },
    { id: 'sm-fake', k: ['fake news', 'misinformation', 'deepfake', 'deep fake', 'fake video', 'fake photo', 'rumour', 'forwarded message', 'viral message'],
      a: '<p>Before you forward something: <b>check the source</b>, search for the same news on trusted sites, look at the date, and watch for edited or AI-made pictures and voices (<b>deepfakes</b>). If it is shocking or asks you to "share to 10 people", it is probably false.</p>' },
    { id: 'sm-time', k: ['screen time', 'addiction', 'too much phone', 'phone addiction', 'gaming addiction', 'digital detox', 'sleep and phone'],
      a: '<p>Healthy habits: set daily limits, keep phones <b>out of the bedroom at night</b>, take breaks every 30 to 45 minutes, and do offline hobbies. If you cannot cut down and it affects school or mood, talk to a parent, teacher or counsellor.</p>' },

    /* ---------- Safe AI usage ---------- */
    { id: 'sa-basics', q: 'How do I use AI safely?', k: ['safe ai', 'ai safety', 'use ai safely', 'safe ai usage', 'responsible ai', 'ethical ai', 'ai ethics', 'ai rules', 'is ai safe', 'ai risks', 'dangers of ai', 'ai for kids'],
      a: '<p><b>Using AI safely:</b></p><ul><li><b>Protect your privacy</b>: never type your name, school, address, phone, photos, passwords or OTPs</li><li><b>Check the facts</b>: AI can be wrong or biased</li><li><b>Stay honest</b>: use AI to learn, not to copy homework, and follow your school\'s rules</li><li><b>Be kind</b>: do not make fake images, voices or messages about real people</li><li>Treat AI as a helper; <b>you</b> make the decision</li></ul><p>Try the ' + P('SafeAIChecker.html', 'Safe AI checker') + ' (after login) to test a prompt before you send it.</p>', f: ['sa-private', 'ga-hall'] },
    { id: 'sa-private', q: 'What should I never tell an AI?', k: ['what not to share with ai', 'personal information ai', 'share with chatgpt', 'private information', 'personal data', 'what should i not tell', 'share my photo', 'share photo', 'share my photos', 'share my name', 'safe to share', 'share my details', 'give my details', 'never tell ai', 'data privacy ai'],
      a: '<p>Never give an AI your <b>full name with school, home address, phone number, email, photos of yourself, passwords, OTPs, bank details</b> or other people\'s private information. Anything you type may be stored or used, so keep prompts about the <i>task</i>, not about <i>you</i>.</p>' },
    { id: 'sa-homework', k: ['homework', 'cheating', 'copy from ai', 'ai for assignment', 'ai for exams', 'plagiarism', 'use ai for homework', 'write my essay'],
      a: '<p>Use AI like a <b>tutor, not a ghost-writer</b>: ask it to explain a concept, quiz you, or check your own draft. Submitting AI-written work as yours is dishonest and often caught. Follow your teacher\'s rules, and say when you used AI.</p>' },
    { id: 'sa-bias', k: ['ai bias', 'bias in ai', 'unfair ai', 'fairness', 'biased', 'discrimination ai'],
      a: '<p><b>AI bias</b> happens when the data it learned from is one-sided or incomplete, so it treats some groups unfairly (for example a face tool that works better for some skin tones). Diverse data, testing, and <b>human review</b> reduce it.</p>' },

    /* ---------- Sustainability ---------- */
    { id: 'su-basics', q: 'Why is saving water and electricity important?', k: ['what is sustainability', 'water and electricity', 'sustainability', 'sustainable', 'environment', 'climate change', 'go green', 'eco friendly', 'green'],
      a: '<p>Water and electricity are limited, and wasting them costs money and harms the environment. Big wins: <b>fix leaks</b> (a tap dripping once a second wastes about 4 litres a day), switch off lights and fans when not needed, use <b>LED bulbs</b> and <b>BEE 5-star</b> appliances, reuse water, and harvest rain. Our <b>Sustainability: Conserving Water and Saving Electricity</b> course (Classes 6 to 9) shows how to measure and cut your home\'s use, and <b>Learning is Fun</b> has a zone on it.</p>', f: ['su-elec', 'su-water'] },
    { id: 'su-water', q: 'How can I save water at home?', k: ['save water', 'saving water', 'conserve water', 'water saving', 'water wastage', 'water conservation', 'rainwater', 'rain water harvesting', 'leaking tap', 'leak', 'dripping', 'bucket bath', 'reuse water', 'water footprint'],
      a: '<p><b>Saving water:</b> repair leaking taps and pipes (find them with a water-meter check when nobody is using water), close taps while brushing, take a bucket bath or a shorter shower, reuse RO reject or washing water for plants and floors, and collect rainwater. Run washing machines with full loads.</p>' },
    { id: 'su-elec', q: 'How can I save electricity?', k: ['save electricity', 'saving electricity', 'save energy', 'conserve energy', 'electricity bill', 'power saving', 'reduce electricity', 'electricity units', 'watts', 'led bulb', 'star rating', 'bee star', 'ac temperature', 'standby power', 'unit', 'kwh', 'energy efficient', 'energy efficiency'],
      a: '<p><b>Electricity</b> is billed in <b>units</b> (1 unit = 1 kWh = 1000 watts used for one hour). Units per day = watts x hours / 1000. Save by: <b>LED lights</b> instead of old bulbs, <b>BLDC fans</b>, setting the AC to 24 to 26 &deg;C, unplugging chargers, and picking <b>5-star</b> appliances (see ' + LINKS.bee + ').</p>' },
    { id: 'su-sdg', k: ['sdg', 'sdgs', 'sustainable development goals', 'un goals', 'global goals', 'sustainable development', 'ai for sustainability', 'ai for good', 'carbon footprint', 'renewable', 'solar'],
      a: '<p>The <b>Sustainable Development Goals</b> are 17 global goals for people and the planet, from clean water (Goal 6) and clean energy (Goal 7) to climate action (Goal 13). See ' + LINKS.sdg + '. brAIght\'s programmes use data and AI on real energy, water, climate and air datasets for exactly these goals.</p>' }
  ];

  /* ------------------------------------------------------------------ finding the right note */
  function stem(w) {
    if (w.length > 4 && /ies$/.test(w)) return w.slice(0, -3) + 'y';
    if (w.length > 4 && /(sses|shes|ches|xes)$/.test(w)) return w.slice(0, -2);
    if (w.length > 3 && /s$/.test(w) && !/(ss|us|is)$/.test(w)) return w.slice(0, -1);
    return w;
  }
  function stems(text) {
    return String(text).toLowerCase().replace(/[^a-z0-9]+/g, ' ').trim().split(' ').filter(Boolean).map(stem).join(' ');
  }
  function has(qs, phrase) { return (' ' + qs + ' ').indexOf(' ' + phrase + ' ') > -1; }
  NOTES.forEach(function (n) {
    n.ks = n.k.map(function (s) {
      var weak = s.charAt(0) === '~', t = weak ? s.slice(1) : s, p = stems(t);
      return { p: p, w: weak ? 1 : (p.indexOf(' ') > -1 ? 3 : 2) };
    });
    n.ns = (n.need || []).map(stems);
  });
  function find(qs) {
    var best = null, bestScore = 0;
    NOTES.forEach(function (n) {
      if (n.ns.length && !n.ns.some(function (w) { return has(qs, w); })) return;
      var s = 0;
      n.ks.forEach(function (k) { if (has(qs, k.p)) s += k.w; });
      if (s > bestScore) { bestScore = s; best = n; }
    });
    return bestScore >= 3 ? best : null;
  }

  /* ------------------------------------------------------------------ the course list (live) */
  var catalogPromise = null;
  function getCatalog() {
    try {
      var c = JSON.parse(sessionStorage.getItem('braight_aissist_cat') || 'null');
      if (c && Date.now() - c.t < 5 * 60 * 1000) return Promise.resolve(c.items);
    } catch (e) { /* no cache */ }
    if (catalogPromise) return catalogPromise;
    catalogPromise = new Promise(function (resolve, reject) {
      var ctl = window.AbortController ? new AbortController() : null;
      var timer = setTimeout(function () { if (ctl) ctl.abort(); reject(new Error('slow')); }, 30000);
      fetch(API_BASE + '/api/public/catalog', ctl ? { signal: ctl.signal } : {})
        .then(function (r) { if (!r.ok) throw new Error('bad'); return r.json(); })
        .then(function (d) {
          clearTimeout(timer);
          var items = (d && d.items) || [];
          try { sessionStorage.setItem('braight_aissist_cat', JSON.stringify({ t: Date.now(), items: items })); } catch (e) { /* ignore */ }
          resolve(items);
        })
        .catch(function (e) { clearTimeout(timer); reject(e); });
    }).then(function (v) { catalogPromise = null; return v; }, function (e) { catalogPromise = null; throw e; });
    return catalogPromise;
  }
  function itemLine(i) {
    var bits = [];
    if (i.level) bits.push(esc(i.level));
    if (i.duration) bits.push(esc(i.duration));
    if (i.lessons) bits.push(i.lessons + (i.lessons === 1 ? ' lesson' : ' lessons'));
    var who = i.audience === 'student' ? 'for students' : i.audience === 'jobseeker' ? 'for job seekers' : '';
    if (who) bits.push(who);
    var price = i.free ? '<b>Free</b>' : '<b>' + esc(i.price || 'See price on My Learning') + '</b>';
    return '<li><b>' + esc(i.title) + '</b>' + (i.kind === 'external' && i.provider ? ' (by ' + esc(i.provider) + ')' : '') +
      (bits.length ? ': ' + bits.join(', ') : '') + ' &middot; ' + price + '</li>';
  }
  function courseAnswer(q, qs) {
    return getCatalog().then(function (all) {
      var courses = all.filter(function (i) { return i.type === 'course'; });
      var tools = all.filter(function (i) { return i.type === 'tool'; });
      var text = function (i) { return (i.title + ' ' + i.description + ' ' + i.topic).toLowerCase(); };
      var notFree = /\bnot free\b/i.test(q);
      var wantFree = !notFree && /\b(free|no cost|zero cost|without paying)\b/i.test(q);
      var wantPaid = notFree || /\b(paid|premium)\b/i.test(q);
      var topics = [];
      if (/python/i.test(q)) topics.push('python');
      if (/gen ?ai|generative/i.test(q)) topics.push('generative', 'genai');
      if (/cbse|class 7|class 8|grade 7|grade 8|computational/i.test(q)) topics.push('cbse', 'computational');
      if (/sustainab|water|electric|energy/i.test(q)) topics.push('sustainab', 'water');
      var list = courses.slice(), head = '';
      if (topics.length) {
        var f = list.filter(function (i) { return topics.some(function (t) { return text(i).indexOf(t) > -1; }); });
        if (f.length) { list = f; head = 'Here is what matches:'; }
        else head = 'I could not find a course with that name right now. Here is the full list:';
      }
      if (/\btools?\b/i.test(q) && !/course/i.test(q)) {
        return '<p>Tools on brAIght are free to use once you log in:</p><ul>' + (tools.length ? tools.map(itemLine).join('') : '<li>Safe AI checker</li><li>Safe passwords</li><li>Daily phrase translator</li><li>Excel insights</li>') + '</ul><p>Find them in <b>My Tools</b>.</p>';
      }
      if (!courses.length) return '<p>No courses are listed right now. Please check <b>My Learning</b> after you log in, or write to ' + LINKS.mail + '.</p>';
      var free = list.filter(function (i) { return i.free; }), paid = list.filter(function (i) { return !i.free; });
      var out;
      if (wantFree && !wantPaid) {
        out = free.length
          ? '<p>These courses are <b>free</b> right now:</p><ul>' + free.map(itemLine).join('') + '</ul>'
          : '<p>None of the courses are marked <b>Free</b> right now.</p>';
        out += '<p>The tools in <b>My Tools</b> are free to use after you log in.</p>';
      } else if (wantPaid && !wantFree) {
        out = paid.length ? '<p>These courses are <b>paid</b>:</p><ul>' + paid.map(itemLine).join('') + '</ul>' : '<p>There are no paid courses in that list right now.</p>';
      } else {
        out = '<p>' + (head || 'Here are the courses on brAIght right now:') + '</p><ul>' + list.map(itemLine).join('') + '</ul>';
        out += '<p>' + free.length + ' of ' + list.length + ' ' + (list.length === 1 ? 'is' : 'are') + ' free. Log in and open <b>My Learning</b> to save a course, add it to your cart and start.</p>';
      }
      return out;
    });
  }

  /* ------------------------------------------------------------------ what to say */
  var CATEGORY_FALLBACKS = [
    { re: /cbse|ncert|board exam|syllabus|curriculum|class (6|7|8|9|10|11|12)\b|grade (6|7|8|9|10|11|12)\b/, name: 'CBSE', links: [LINKS.cbseCirc, LINKS.cbseExam, LINKS.ncert] },
    { re: /python|pandas|numpy|programming|coding|\bcode\b|\bpip\b/, name: 'Python', links: [LINKS.pyGuide, LINKS.pyTut, 'Our <b>Python for Starters</b> guide on My Learning'] },
    { re: /generative|gen ai|genai|chatgpt|gpt|llm|prompt|claude|gemini|copilot|chatbot|neural|machine learning|artificial intelligence|\bai\b/, name: 'Gen AI', links: [LINKS.indiaAI, LINKS.claudePrompt, 'Our <b>Generative AI for Starters</b> guide on My Learning'] },
    { re: /social media|instagram|facebook|whatsapp|snapchat|youtube|cyber|online safety|internet safety|stranger|scam|phishing|hack/, name: 'Social media safety', links: [LINKS.cyber, LINKS.childline] },
    { re: /safe ai|ai safety|responsible ai|ethic|bias|deepfake/, name: 'Safe AI', links: [LINKS.indiaAI, P('SafeAIChecker.html', 'Safe AI checker') + ' (after login)'] },
    { re: /sustainab|water|electric|energy|climate|environment|recycl|solar|pollution|\bsdg|carbon|green/, name: 'Sustainability', links: [LINKS.sdg, LINKS.bee, 'Our <b>Sustainability</b> course on My Learning'] },
    { re: /braight|website|login|log in|sign up|account|password|payment|subscription|my learning|my tasks|workspace/, name: 'Website', links: ['Write to ' + LINKS.mail] }
  ];
  function refusal() {
    return '<p>I\'m sorry, I cannot answer this question. Please ask questions/queries related to: <b>' + esc(TOPICS) + '</b>.</p>';
  }
  function topicList() {
    return '<p>I can help with: <b>' + esc(TOPICS) + '</b>.</p><p>Try one of the buttons below, or type your own question.</p>';
  }
  function answer(q) {
    var t = q.trim();
    var low = t.toLowerCase();
    if (/^(hi|hello|hey|hii|namaste|good (morning|afternoon|evening))\b/.test(low) && t.split(/\s+/).length <= 4)
      return { h: '<p>Hello! I\'m <b>AIssist</b>, the brAIght helper. Ask me about the website, our courses, the CBSE curriculum, Python, Gen AI, staying safe online, or sustainability.</p>', chips: ['courses', 'g8', 'sm-basics'] };
    if (/^(thanks|thank you|thx|ok thanks|great|nice|cool)\b/.test(low)) return { h: '<p>You\'re welcome! Ask me anything else about brAIght or learning.</p>' };
    if (/^(bye|goodbye|see you)\b/.test(low)) return { h: '<p>Goodbye! Stay safe and keep learning.</p>' };
    if (/^(help|menu|topics|what can you (do|answer)|what do you know|options)\b/.test(low) || /what can i ask/.test(low)) return { h: topicList(), chips: ['courses', 'g8', 'cbsenews', 'py-what', 'sm-basics', 'su-basics'] };
    if (/(ignore|forget|disregard|override).{0,25}(instruction|rule|prompt)|system prompt|reveal your|jailbreak|developer mode|pretend (to be|you are)|act as (a|an|if)|you are now/.test(low)) return { h: refusal() };
    var qs = stems(t);
    var n = find(qs);
    if (n) return { note: n, chips: n.f || [] };
    for (var i = 0; i < CATEGORY_FALLBACKS.length; i++) {
      var c = CATEGORY_FALLBACKS[i];
      if (c.re.test(low)) {
        return { h: '<p>I don\'t have a ready answer for that in my notes, but these are good places to look:</p><ul>' +
          c.links.map(function (l) { return '<li>' + l + '</li>'; }).join('') + '</ul><p>You can also try rephrasing, or press <b>Topics</b> to see what I know.</p>' };
      }
    }
    return { h: refusal() };
  }

  /* ------------------------------------------------------------------ look and feel */
  function avatar(size) {
    return '<svg width="' + size + '" height="' + size + '" viewBox="0 0 64 64" aria-hidden="true" focusable="false">' +
      '<circle cx="32" cy="32" r="31" fill="#E8DFC8"/>' +
      '<path d="M7 62C8 49 19 44 32 44C45 44 56 49 57 62Z" fill="#17324F"/>' +
      '<path d="M26 44L32 52L38 44Z" fill="#F4EFE2"/>' +
      '<rect x="28" y="36" width="8" height="10" rx="3" fill="#E9B98F"/>' +
      '<path d="M44 26C52 28 53 40 47 47C49 39 47 33 42 31Z" fill="#3B2A22"/>' +
      '<ellipse cx="32" cy="29" rx="11.5" ry="12.5" fill="#F1C9A5"/>' +
      '<path d="M19.5 29C19 17 26 13.5 32 13.5C38 13.5 45 17 44.5 29C41 22.5 37 21 32 21C27 21 23 22.5 19.5 29Z" fill="#3B2A22"/>' +
      '<path d="M18.5 31C18 15 26 9.5 32 9.5C38 9.5 46 15 45.5 31" fill="none" stroke="#17324F" stroke-width="3" stroke-linecap="round"/>' +
      '<rect x="14.5" y="27" width="6" height="11" rx="3" fill="#17324F"/><rect x="43.5" y="27" width="6" height="11" rx="3" fill="#17324F"/>' +
      '<rect x="16" y="29.5" width="3" height="6" rx="1.5" fill="#C89B5C"/><rect x="45" y="29.5" width="3" height="6" rx="1.5" fill="#C89B5C"/>' +
      '<path d="M46.5 37C47 45 42 47.5 36 46.5" fill="none" stroke="#17324F" stroke-width="2.2" stroke-linecap="round"/>' +
      '<circle cx="34.8" cy="46.4" r="2.6" fill="#C89B5C"/>' +
      '</svg>';
  }
  var CSS =
    '#aissist-launch{position:fixed;right:0;top:50%;transform:translateY(-50%);z-index:900;display:flex;flex-direction:column;align-items:center;gap:4px;width:108px;padding:12px 8px 10px;' +
      'background:var(--panel,#FBFCFD);color:var(--navy,#17324F);border:1px solid var(--border,#DCE3EC);border-right:0;border-radius:16px 0 0 16px;box-shadow:-4px 6px 18px rgba(0,0,0,.14);cursor:pointer;font-family:inherit;text-align:center;line-height:1.15}' +
    '#aissist-launch:hover{background:var(--bg,#fff);box-shadow:-6px 8px 22px rgba(0,0,0,.2)}' +
    '#aissist-launch:focus-visible{outline:3px solid var(--amber,#C89B5C);outline-offset:2px}' +
    '#aissist-launch .ai-name{font-family:"Source Serif 4",Georgia,serif;font-weight:700;font-size:15px;letter-spacing:.01em;margin-top:2px}' +
    '#aissist-launch .ai-name b{color:var(--moss,#7A9471)}' +
    '#aissist-launch .ai-sub{font-size:12.5px;color:var(--sub,#5B6B7D);font-style:italic}' +
    '#aissist-panel{position:fixed;right:16px;bottom:16px;z-index:910;width:380px;max-width:calc(100vw - 24px);height:min(600px,calc(100vh - 32px));display:flex;flex-direction:column;background:var(--bg,#fff);color:var(--text,#2B3A4A);' +
      'border:1px solid var(--border,#DCE3EC);border-radius:16px;box-shadow:0 14px 40px rgba(0,0,0,.28);overflow:hidden;font-family:"Source Sans 3",Arial,sans-serif;font-size:15px;line-height:1.5}' +
    '#aissist-panel[hidden]{display:none}' +
    '#aissist-panel .ai-head{display:flex;align-items:center;gap:10px;padding:10px 12px;background:var(--navy,#17324F);color:var(--bg,#fff)}' +
    '#aissist-panel .ai-head .t{flex:1;min-width:0}' +
    '#aissist-panel .ai-head .t b{display:block;font-family:"Source Serif 4",Georgia,serif;font-size:17px}' +
    '#aissist-panel .ai-head .t span{font-size:12.5px;opacity:.85}' +
    '#aissist-panel .ai-head button{background:transparent;border:1px solid rgba(255,255,255,.45);color:inherit;border-radius:8px;padding:5px 10px;font:inherit;font-size:13px;cursor:pointer}' +
    '#aissist-panel .ai-head button:hover{background:rgba(255,255,255,.15)}' +
    '#aissist-msgs{flex:1;overflow-y:auto;padding:14px 12px;display:flex;flex-direction:column;gap:10px;background:var(--panel,#FBFCFD)}' +
    '#aissist-msgs .m{max-width:92%;padding:9px 12px;border-radius:14px;overflow-wrap:anywhere}' +
    '#aissist-msgs .m p{margin:0 0 8px}#aissist-msgs .m p:last-child,#aissist-msgs .m ul:last-child{margin-bottom:0}' +
    '#aissist-msgs .m ul{margin:0 0 8px;padding-left:20px}#aissist-msgs .m li{margin:3px 0}' +
    '#aissist-msgs .m code{background:var(--border,#DCE3EC);padding:1px 5px;border-radius:5px;font-size:13.5px}' +
    '#aissist-msgs .m a{color:var(--navy,#17324F);text-decoration:underline;text-underline-offset:2px;font-weight:600}' +
    '#aissist-msgs .bot{align-self:flex-start;background:var(--bg,#fff);border:1px solid var(--border,#DCE3EC);border-bottom-left-radius:4px}' +
    '#aissist-msgs .me{align-self:flex-end;background:var(--navy,#17324F);color:var(--bg,#fff);border-bottom-right-radius:4px}' +
    '#aissist-msgs .typing{color:var(--sub,#5B6B7D);font-style:italic}' +
    '#aissist-chips{display:flex;flex-wrap:wrap;gap:6px;padding:8px 12px 0;background:var(--panel,#FBFCFD);max-height:104px;overflow-y:auto}' +
    '#aissist-chips button{font:inherit;font-size:13px;padding:5px 11px;border-radius:999px;border:1px solid var(--border,#DCE3EC);background:var(--bg,#fff);color:var(--navy,#17324F);cursor:pointer;text-align:left}' +
    '#aissist-chips button:hover{border-color:var(--amber,#C89B5C)}' +
    '#aissist-form{display:flex;gap:8px;padding:10px 12px 6px;background:var(--panel,#FBFCFD)}' +
    '#aissist-form input{flex:1;min-width:0;padding:10px 12px;border:1px solid var(--border,#DCE3EC);border-radius:10px;background:var(--bg,#fff);color:var(--text,#2B3A4A);font:inherit;font-size:16px}' +
    '#aissist-form input:focus-visible,#aissist-form button:focus-visible,#aissist-chips button:focus-visible,#aissist-panel .ai-head button:focus-visible{outline:2px solid var(--amber,#C89B5C);outline-offset:2px}' +
    '#aissist-form button{background:var(--amber,#C89B5C);color:#17324F;border:0;border-radius:10px;padding:0 16px;font:inherit;font-weight:700;cursor:pointer}' +
    '#aissist-form button[disabled]{opacity:.55;cursor:default}' +
    '#aissist-note{padding:0 12px 10px;font-size:11.5px;color:var(--label,#8793A3);background:var(--panel,#FBFCFD)}' +
    '@media (max-width:560px){#aissist-launch{width:84px;padding:9px 5px 8px}#aissist-launch svg{width:44px;height:44px}#aissist-launch .ai-name{font-size:13px}#aissist-launch .ai-sub{font-size:11px}' +
      '#aissist-panel{right:0;left:0;bottom:0;width:100%;max-width:100%;height:min(82vh,640px);border-radius:16px 16px 0 0}}' +
    '@media print{#aissist-launch,#aissist-panel{display:none!important}}' +
    '@media (prefers-reduced-motion:no-preference){#aissist-launch{transition:box-shadow .15s,background .15s}}';

  var launch, panel, msgs, chips, form, input, sendBtn, state = { open: false, log: [] };

  function save() {
    try { sessionStorage.setItem(STORE, JSON.stringify({ open: state.open, log: state.log.slice(-40) })); } catch (e) { /* storage off */ }
  }
  // Re-draw an old bot message: keep only simple tags and safe links.
  function clean(html) {
    var doc = new DOMParser().parseFromString('<div>' + html + '</div>', 'text/html'), ok = { A: 1, B: 1, I: 1, P: 1, UL: 1, LI: 1, CODE: 1, BR: 1, EM: 1, STRONG: 1 };
    (function walk(node) {
      Array.prototype.slice.call(node.childNodes).forEach(function (c) {
        if (c.nodeType === 8) { node.removeChild(c); return; }
        if (c.nodeType !== 1) return;
        if (!ok[c.tagName]) { node.replaceChild(document.createTextNode(c.textContent), c); return; }
        Array.prototype.slice.call(c.attributes).forEach(function (a) {
          var n = a.name.toLowerCase(), v = a.value;
          var keep = c.tagName === 'A' && ((n === 'href' && /^(https:\/\/|mailto:info@braight\.in$|[A-Za-z]+\.html$)/.test(v)) || (n === 'target' && v === '_blank') || (n === 'rel' && /^noopener/.test(v)));
          if (!keep) c.removeAttribute(a.name);
        });
        walk(c);
      });
    })(doc.body.firstChild);
    return doc.body.firstChild.innerHTML;
  }
  function addMsg(who, html, plain) {
    var d = document.createElement('div');
    d.className = 'm ' + (who === 'me' ? 'me' : 'bot');
    if (who === 'me') d.textContent = plain; else d.innerHTML = html;
    msgs.appendChild(d);
    msgs.scrollTop = msgs.scrollHeight;
    return d;
  }
  function setChips(ids, labels) {
    chips.innerHTML = '';
    (labels || []).forEach(function (l) {
      var b = document.createElement('button');
      b.type = 'button'; b.textContent = l; b.addEventListener('click', function () { ask(l); });
      chips.appendChild(b);
    });
  }
  function chipLabels(ids) {
    var out = [];
    (ids || []).forEach(function (id) {
      for (var i = 0; i < NOTES.length; i++) if (NOTES[i].id === id && NOTES[i].q) out.push(NOTES[i].q);
    });
    return out;
  }
  var START_CHIPS = ['What courses are available?', 'Which courses are free?', 'Important chapters in Grade 8 CBSE AI?', 'How do I stay safe on social media?', 'Where are the latest CBSE circulars?', 'Topics'];
  var busy = false;
  function touch() { try { if (window.AppSession && AppSession.touch) AppSession.touch(); } catch (e) { /* ignore */ } }

  function ask(text) {
    text = String(text || '').replace(/\s+/g, ' ').trim().slice(0, 300);
    if (!text || busy) return;
    touch();
    busy = true; sendBtn.disabled = true;
    addMsg('me', '', text); state.log.push({ r: 'u', t: text });
    chips.innerHTML = '';
    var typing = addMsg('bot', 'Thinking\u2026'); typing.classList.add('typing');
    var res = text.toLowerCase() === 'topics' ? { h: topicList(), chips: ['courses', 'g8', 'cbsenews', 'py-what', 'sm-basics', 'su-basics'] } : answer(text);
    var done = function (html) {
      typing.classList.remove('typing'); typing.innerHTML = html;
      state.log.push({ r: 'b', h: html });
      setChips(null, chipLabels(res.chips).concat(res.chips && res.chips.length ? [] : ['Topics']));
      msgs.scrollTop = msgs.scrollHeight;
      busy = false; sendBtn.disabled = false; save(); input.focus();
    };
    var qs = stems(text);
    if (res.note) {
      var out;
      try { out = typeof res.note.a === 'function' ? res.note.a(text, qs) : res.note.a; } catch (e) { out = '<p>Sorry, something went wrong. Please try again.</p>'; }
      Promise.resolve(out).then(done, function () {
        done('<p>I could not load the course list just now (our server may be waking up, which can take a minute). Please try again shortly, or log in and open <b>My Learning</b>.</p>');
      });
    } else {
      setTimeout(function () { done(res.h); }, 250);
    }
  }

  function open() {
    state.open = true; panel.hidden = false; launch.setAttribute('aria-expanded', 'true'); save();
    if (!msgs.children.length) {
      addMsg('bot', '<p>Hi! I\'m <b>AIssist</b>. Ask me about brAIght, our courses, the CBSE curriculum, Python, Gen AI, online safety or sustainability.</p>');
      setChips(null, START_CHIPS);
    }
    msgs.scrollTop = msgs.scrollHeight;
    setTimeout(function () { input.focus(); }, 30);
  }
  function close(back) {
    state.open = false; panel.hidden = true; launch.setAttribute('aria-expanded', 'false'); save();
    if (back !== false) launch.focus();
  }

  function build() {
    var st = document.createElement('style'); st.textContent = CSS; document.head.appendChild(st);

    launch = document.createElement('button');
    launch.type = 'button'; launch.id = 'aissist-launch';
    launch.setAttribute('aria-haspopup', 'dialog'); launch.setAttribute('aria-expanded', 'false'); launch.setAttribute('aria-controls', 'aissist-panel');
    launch.setAttribute('aria-label', 'Ask AIssist. Ask anything?');
    launch.innerHTML = avatar(52) + '<span class="ai-name">ASK <b>AI</b>ssist</span><span class="ai-sub">ask anything?</span>';
    launch.addEventListener('click', function () { state.open ? close() : open(); });

    panel = document.createElement('section');
    panel.id = 'aissist-panel'; panel.hidden = true;
    panel.setAttribute('role', 'dialog'); panel.setAttribute('aria-label', 'AIssist chat helper');
    panel.innerHTML =
      '<div class="ai-head">' + avatar(38) + '<div class="t"><b>AIssist</b><span>brAIght helper</span></div>' +
      '<button type="button" id="aissist-clear" aria-label="Start a new chat">New chat</button><button type="button" id="aissist-x" aria-label="Close chat">Close</button></div>' +
      '<div id="aissist-msgs" role="log" aria-live="polite" aria-relevant="additions"></div>' +
      '<div id="aissist-chips"></div>' +
      '<form id="aissist-form" autocomplete="off"><input id="aissist-in" type="text" maxlength="300" placeholder="Type your question" aria-label="Type your question"><button type="submit" id="aissist-send">Send</button></form>' +
      '<div id="aissist-note">Answers come from brAIght\'s own notes and official links and can be incomplete. Your questions stay in your browser. Please do not type passwords or personal details.</div>';
    document.body.appendChild(launch); document.body.appendChild(panel);

    msgs = panel.querySelector('#aissist-msgs'); chips = panel.querySelector('#aissist-chips');
    form = panel.querySelector('#aissist-form'); input = panel.querySelector('#aissist-in'); sendBtn = panel.querySelector('#aissist-send');
    form.addEventListener('submit', function (e) { e.preventDefault(); var v = input.value; input.value = ''; ask(v); });
    input.addEventListener('input', touch);
    panel.querySelector('#aissist-x').addEventListener('click', function () { close(); });
    panel.querySelector('#aissist-clear').addEventListener('click', function () {
      msgs.innerHTML = ''; state.log = []; save(); open();
    });
    panel.addEventListener('keydown', function (e) {
      if (e.key === 'Escape') { e.stopPropagation(); close(); }
    });

    // Bring back this tab's earlier chat (it follows you from page to page).
    try {
      var s = JSON.parse(sessionStorage.getItem(STORE) || 'null');
      if (s && s.log && s.log.length) {
        state.log = s.log.slice(-40);
        state.log.forEach(function (m) { if (m.r === 'u') addMsg('me', '', String(m.t || '')); else addMsg('bot', clean(String(m.h || ''))); });
        setChips(null, START_CHIPS);
      }
      if (s && s.open) open();
    } catch (e) { /* start fresh */ }
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', build); else build();

  // For tests and for pages that want to open the helper from their own button.
  window.AIssist = { open: open, close: close, ask: function (t) { open(); ask(t); } };
})();
