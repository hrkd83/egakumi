ResponseToolsTests.Run();
Console.WriteLine("Responses references, shell environments and tool selection");
ResponseImagesTests.Run();
Console.WriteLine("Image replay and continuation boundaries");
await SocketMessagesTests.RunAsync();
await SessionTests.RunAsync();
